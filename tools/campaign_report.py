"""Render a player-facing campaign report from campaign_sim JSONL output.

Usage:
    python -m astrbot_plugin_ghost_domain.tools.campaign_report work/campaign.jsonl \
        --mode solo --sample 1 --output work/campaign-report.md

The generated document labels simulation evidence separately from QQ runtime
acceptance and retains the commands, replies, progress snapshots, branches,
chapter outcomes, retries, and known coverage limits for one selected sample.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import platform
import re
import shlex
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw_line.strip():
            continue
        try:
            record = json.loads(raw_line)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"invalid JSONL at line {line_number}: {error.msg}"
            ) from error
        if not isinstance(record, dict):
            raise ValueError(f"expected a JSON object at line {line_number}")
        records.append(record)
    return records


def _read_json_artifact(path: Path, allow_jsonl_prefix: bool = False) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8")
    try:
        value = json.loads(raw_text)
    except json.JSONDecodeError:
        if not allow_jsonl_prefix:
            raise ValueError(f"invalid JSON artifact: {path}")
        value = None
        for line in raw_text.splitlines():
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                value = candidate
                break
    if not isinstance(value, dict):
        raise ValueError(f"JSON artifact must contain an object: {path}")
    return value


def _read_csv_artifact(path: Path) -> dict[str, Any]:
    metadata: dict[str, str] = {}
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if line.lstrip().startswith("#"):
            comment = line.lstrip()[1:].strip()
            for field in comment.split(";"):
                key, separator, value = field.partition("=")
                if separator:
                    metadata[key.strip()] = value.strip()
            continue
        lines.append(line)
    if not lines:
        return {"metadata": metadata, "rows": []}
    return {
        "metadata": metadata,
        "rows": list(csv.DictReader(io.StringIO("\n".join(lines)))),
    }


def _markdown_cell(value: Any) -> str:
    if value is None:
        return "—"
    rendered = str(value).replace("\n", "<br>").replace("|", "\\|")
    return rendered or "—"


def _state_delta(before: Any, after: Any) -> str:
    if not isinstance(before, dict) or not isinstance(after, dict):
        return "状态摘要缺失"
    changed = [
        f"{key}：{before.get(key, '—')} → {after.get(key, '—')}"
        for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key)
    ]
    if not changed:
        return "摘要字段无变化"
    return "；".join(changed)


def _format_member_progress(progress: Any) -> list[str]:
    if not isinstance(progress, dict):
        return ["未提供成员档案摘要。"]
    lines: list[str] = []
    for role, member in progress.items():
        if not isinstance(member, dict):
            continue
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(value)
                for value in (
                    role,
                    member.get("mainline_completed"),
                    member.get("ascended"),
                    len(member.get("owned_ghosts", [])),
                    member.get("max_ghost_slots"),
                    member.get("soul_shards"),
                    member.get("passed_days"),
                    member.get("lifespan_days"),
                )
            )
            + " |"
        )
    return lines or ["未提供成员档案摘要。"]


def _format_attempts(attempts: Any, optional: bool = False) -> list[str]:
    if not isinstance(attempts, list) or not attempts:
        return ["本样本没有记录章节尝试。"]
    lines: list[str] = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        if optional:
            domain_id = str(
                attempt.get("domain_name")
                or attempt.get("domain_id", "可选副本")
            )
            attempt_rows = attempt.get("attempts", [])
        else:
            domain_id = str(
                attempt.get("domain_name")
                or attempt.get("domain_id", "未知副本")
            )
            attempt_rows = [attempt]
        if not isinstance(attempt_rows, list):
            continue
        for row in attempt_rows:
            if not isinstance(row, dict):
                continue
            branches = row.get("branch_choices", [])
            branch_text = ", ".join(
                f"{item.get('parent_id', '')}:{item.get('choice_id', '')}"
                for item in branches
                if isinstance(item, dict)
            )
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(value)
                    for value in (
                        domain_id,
                        row.get("attempt", 1),
                        row.get("outcome"),
                        row.get("leader_completed", row.get("all_members_completed")),
                        row.get("actions"),
                        row.get("rest_days"),
                        branch_text,
                    )
                )
                + " |"
            )
    return lines or ["没有章节尝试明细。"]


def _format_play_metrics(metrics: Any) -> list[str]:
    if not isinstance(metrics, dict) or not metrics:
        return ["未附战役尝试汇总指标。"]
    outcome_counts = metrics.get("attempt_outcomes", {})
    outcome_text = "、".join(
        f"{name} {count} 次" for name, count in outcome_counts.items()
    ) or "无尝试记录"
    deadlock_attempts = int(metrics.get("deadlock_attempts", 0) or 0)
    deadlock_successful_pairs = int(
        metrics.get("deadlock_successful_pairs", 0) or 0
    )
    deadlock_rate = (
        f"（成功率 {deadlock_successful_pairs / deadlock_attempts:.1%}）"
        if deadlock_attempts
        else "（本样本未尝试）"
    )
    lines = [
        f"尝试结果：{_markdown_cell(outcome_text)}",
        f"主线重试：{metrics.get('mainline_retry_count', 0)} 次；可选副本重试：{metrics.get('optional_retry_count', 0)} 次；"
        f"已完成可选副本：{metrics.get('optional_domains_completed', 0)}；未完成/次数耗尽：{metrics.get('optional_domains_incomplete', 0)}。",
        f"死机策略共 {deadlock_attempts} 次尝试，成功 {deadlock_successful_pairs} 对{deadlock_rate}。",
        "",
        "| 成员 | 死机尝试 | 成功死机对数 | 达到结算门槛的尝试 | 主线档案结算数 | 可选副本档案结算数 | 本战役捕获驭鬼 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    member_metrics = metrics.get("member_metrics", {})
    if isinstance(member_metrics, dict):
        for role, member in member_metrics.items():
            if not isinstance(member, dict):
                continue
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(value)
                    for value in (
                        role,
                        member.get("deadlock_attempts", 0),
                        member.get("deadlock_successful_pairs", 0),
                        member.get("settlement_eligible_attempts", 0),
                        member.get("mainline_chapter_clears", 0),
                        member.get("optional_chapter_clears", 0),
                        "、".join(member.get("captured_ghost_ids", [])) or "无",
                    )
                )
                + " |"
            )
    return lines


def _failure_records(campaign: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    for attempt in campaign.get("attempts", []):
        if not isinstance(attempt, dict):
            continue
        if attempt.get("outcome") != "completed" or not attempt.get(
            "leader_completed", False
        ):
            failures.append(
                f"主线 {attempt.get('domain_id', '未知副本')} 第 {attempt.get('attempt', '?')} 次尝试"
                f"结果为 {attempt.get('outcome', '未记录')}，完成状态为 {attempt.get('leader_completed', False)}。"
            )
    for domain in campaign.get("optional_results", []):
        if not isinstance(domain, dict) or domain.get("status") == "completed":
            continue
        failures.append(
            f"可选副本 {domain.get('domain_id', '未知副本')} 状态为 {domain.get('status', '未记录')}，"
            f"未完成成员：{', '.join(domain.get('incomplete_members', [])) or '无记录'}。"
        )
    if campaign.get("progression_blocked"):
        failures.append(
            f"战役停止原因为 {campaign.get('stop_reason') or '未记录'}，"
            f"主线完成 {campaign.get('mainline_completed', 0)}/{campaign.get('mainline_expected', 0)} 章。"
        )
    for action in campaign.get("player_journal", []):
        if not isinstance(action, dict) or action.get("type") != "rejected_action":
            continue
        before = action.get("before")
        after = action.get("after")
        state_delta = _state_delta(before, after)
        failures.append(
            f"玩家操作卡点 #{action.get('sequence', '?')}（{action.get('actor_role', '未知成员')}）"
            f"`{_markdown_cell(action.get('command'))}` 被拒绝："
            f"{_markdown_cell(action.get('result_text'))} 状态变化：{_markdown_cell(state_delta)}。"
            "此项是待人工判读的操作结果，不自动归类为代码缺陷。"
        )
    return failures


def _format_player_journal(journal: Any) -> list[str]:
    if not isinstance(journal, list) or not journal:
        return ["该记录没有跨章节玩家操作日志。"]
    lines: list[str] = []
    for item in journal:
        if not isinstance(item, dict):
            continue
        lines.extend(
            [
                f"#### {item.get('sequence', '?')} · {item.get('actor_role', '未知成员')} · {item.get('type', '操作')}",
                "",
                f"指令：`{_markdown_cell(item.get('command'))}`",
                "",
                f"回复：{_markdown_cell(item.get('result_text'))}",
            ]
        )
        available = item.get("available_commands", [])
        if available:
            lines.extend(
                [
                    "",
                    "当时可选指令："
                    + "、".join(f"`{_markdown_cell(command)}`" for command in available),
                ]
            )
        if "before" in item or "after" in item:
            lines.extend(
                [
                    "",
                    f"状态变化：{_markdown_cell(_state_delta(item.get('before'), item.get('after')))}",
                ]
            )
        lines.append("")
    return lines or ["日志对象为空。"]


def _metadata_value(metadata: dict[str, Any], key: str, fallback: Any = "未记录") -> Any:
    return metadata.get(key, fallback)


def _campaign_batch_summary(
    records: list[dict[str, Any]], mode: str, plugin_version: str
) -> list[str]:
    """Summarize all persistent campaign samples for the selected mode."""
    campaigns = [
        record
        for record in records
        if record.get("record_type") == "campaign" and record.get("mode") == mode
    ]
    if not campaigns:
        return ["JSONL 中没有该模式的持久战役样本。"]

    metadata = next(
        (record for record in records if record.get("record_type") == "metadata"), {}
    )
    expected_sample_count = int(metadata.get("samples", 0) or 0)
    campaigns_by_group: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for record in campaigns:
        version = str(record.get("plugin_version", "未标记"))
        party_size = max(1, int(record.get("party_size", 1) or 1))
        campaigns_by_group.setdefault((version, party_size), []).append(record)
    sample_indexes_by_group = {
        group: sorted(
            {
                int(record.get("sample", -1))
                for record in group_campaigns
                if int(record.get("sample", -1)) >= 0
            }
        )
        for group, group_campaigns in campaigns_by_group.items()
    }
    complete_sample_groups = sum(
        len(group_campaigns) == expected_sample_count
        and sample_indexes_by_group[group] == list(range(expected_sample_count))
        for group, group_campaigns in campaigns_by_group.items()
    )
    sample_index_complete = (
        expected_sample_count > 0
        and bool(campaigns_by_group)
        and complete_sample_groups == len(campaigns_by_group)
    )
    sample_indexes = sorted(
        {index for indexes in sample_indexes_by_group.values() for index in indexes}
    )

    table = [
        f"样本总数：实际 {len(campaigns)} / 声明每组 {expected_sample_count or '未记录'}，"
        f"版本/队伍组 {len(campaigns_by_group)}，完整组 {complete_sample_groups}。"
        "不同插件版本与队伍规模分别统计，不混算置信区间。",
        "样本索引："
        + (
            "完整"
            if sample_index_complete
            else f"不完整；已记录索引 {sample_indexes[:20]}"
        ),
        "",
        "| 插件版本 | 队伍人数 | 样本 | 队长升格 | 升格率95%区间 | 全体成员主线完成 | 平均尝试 | 平均行动/人 | 平均休息天数 | 可选副本完成/未完成 | 平均死机尝试/样本 | 平均成功对数/样本 | 死机成功率 |",
        "| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for (version, party_size), group_campaigns in sorted(campaigns_by_group.items()):
        sample_count = len(group_campaigns)
        ascended_count = sum(
            record.get("ascended") is True
            and record.get("outcome") == "ascended"
            for record in group_campaigns
        )
        rate = ascended_count / sample_count
        z_score = 1.96
        denominator = 1 + z_score * z_score / sample_count
        center = (rate + z_score * z_score / (2 * sample_count)) / denominator
        margin = (
            z_score
            * math.sqrt(
                rate * (1 - rate) / sample_count
                + z_score * z_score / (4 * sample_count * sample_count)
            )
            / denominator
        )
        attempts = [
            int(record.get("attempt_count", 0) or 0) for record in group_campaigns
        ]
        actions_per_player = [
            int(record.get("total_actions", 0) or 0)
            / max(1, int(record.get("party_size", 1) or 1))
            for record in group_campaigns
        ]
        rest_days = [
            int(record.get("total_rest_days", 0) or 0)
            for record in group_campaigns
        ]
        optional_completed = sum(
            int(record.get("play_metrics", {}).get("optional_domains_completed", 0) or 0)
            for record in group_campaigns
        )
        optional_incomplete = sum(
            int(record.get("play_metrics", {}).get("optional_domains_incomplete", 0) or 0)
            for record in group_campaigns
        )
        deadlock_attempts = sum(
            int(record.get("play_metrics", {}).get("deadlock_attempts", 0) or 0)
            for record in group_campaigns
            if isinstance(record.get("play_metrics", {}), dict)
        )
        deadlock_successful_pairs = sum(
            int(
                record.get("play_metrics", {}).get(
                    "deadlock_successful_pairs", 0
                )
                or 0
            )
            for record in group_campaigns
            if isinstance(record.get("play_metrics", {}), dict)
        )
        deadlock_success_rate = (
            f"{deadlock_successful_pairs / deadlock_attempts:.1%}"
            if deadlock_attempts
            else "无尝试"
        )
        member_count = 0
        members_completed_all_mainline = 0
        for record in group_campaigns:
            expected_mainline = int(record.get("mainline_expected", 0) or 0)
            member_progress = record.get("member_progress", {})
            if not isinstance(member_progress, dict):
                continue
            for member in member_progress.values():
                if not isinstance(member, dict):
                    continue
                member_count += 1
                if int(member.get("mainline_completed", 0) or 0) >= expected_mainline:
                    members_completed_all_mainline += 1
        table.append(
            "| "
            + " | ".join(
                _markdown_cell(value)
                for value in (
                    version,
                    party_size,
                    sample_count,
                    f"{ascended_count}/{sample_count}",
                    f"{center - margin:.3f}–{center + margin:.3f}",
                    f"{members_completed_all_mainline}/{member_count}",
                    f"{sum(attempts) / sample_count:.2f}",
                    f"{sum(actions_per_player) / sample_count:.2f}",
                    f"{sum(rest_days) / sample_count:.2f}",
                    f"{optional_completed}/{optional_incomplete}",
                    f"{deadlock_attempts / sample_count:.2f}",
                    f"{deadlock_successful_pairs / sample_count:.2f}",
                    deadlock_success_rate,
                )
            )
            + " |"
        )
    versions = sorted({version for version, _party_size in campaigns_by_group})
    version_matches = bool(versions) and all(
        version == plugin_version for version in versions
    )
    stop_reasons = Counter(str(record.get("stop_reason") or "无") for record in campaigns)
    table.extend(
        [
            "",
            "版本核对："
            + (
                "全部与报告版本匹配。"
                if version_matches
                else f"样本版本包含 {', '.join(versions)}；报告版本为 `{plugin_version}`，只有匹配版本组可作为当前版本证据。"
            ),
            "停止原因："
            + (
                "、".join(
                    f"{reason} {count} 个样本"
                    for reason, count in sorted(stop_reasons.items())
                )
                or "无"
            ),
        ]
    )
    table.extend(["", "失败尝试分布（按插件版本和队伍人数）"])
    for (version, party_size), group_campaigns in sorted(campaigns_by_group.items()):
        outcome_counts: Counter[str] = Counter()
        failed_domains: Counter[str] = Counter()
        for record in group_campaigns:
            play_metrics = record.get("play_metrics", {})
            recorded_outcomes = (
                play_metrics.get("attempt_outcomes", {})
                if isinstance(play_metrics, dict)
                else {}
            )
            outcome_counts.update(
                {
                    str(outcome): int(count)
                    for outcome, count in recorded_outcomes.items()
                }
            )
            for attempt in record.get("attempts", []):
                if not isinstance(attempt, dict):
                    continue
                if attempt.get("outcome") != "completed" or not attempt.get(
                    "leader_completed", False
                ):
                    failed_domains[str(attempt.get("domain_id", "未知副本"))] += 1
            for domain in record.get("optional_results", []):
                if not isinstance(domain, dict):
                    continue
                for attempt in domain.get("attempts", []):
                    if not isinstance(attempt, dict):
                        continue
                    if attempt.get("outcome") != "completed" or not attempt.get(
                        "all_members_completed", False
                    ):
                        failed_domains[str(domain.get("domain_id", "未知副本"))] += 1
        outcome_text = "、".join(
            f"{outcome} {count} 次"
            for outcome, count in sorted(outcome_counts.items())
        ) or "没有尝试级结果统计"
        failed_domain_text = "、".join(
            f"{domain} {count} 次"
            for domain, count in sorted(
                failed_domains.items(), key=lambda item: (-item[1], item[0])
            )
        ) or "没有记录未完成尝试"
        table.append(
            f"- `{version}` / {party_size}人队伍，结局：{outcome_text}；"
            f"未完成副本尝试：{failed_domain_text}。"
        )
    return table


def _simulation_command(metadata: dict[str, Any]) -> str:
    modes = metadata.get("modes", ["solo"])
    mode = "both" if len(modes) > 1 else str(modes[0])
    command = [
        "python",
        "-m",
        "astrbot_plugin_ghost_domain.tools.campaign_sim",
        "--samples",
        str(metadata.get("samples", 1)),
        "--mode",
        mode,
        "--seed",
        str(metadata.get("seed", "未记录")),
        "--party-size",
        str(metadata.get("party_size", 2)),
    ]
    if metadata.get("max_attempts_per_domain") is not None:
        command.extend(
            ["--max-attempts-per-domain", str(metadata["max_attempts_per_domain"])]
        )
    if not metadata.get("include_events", True):
        command.append("--no-events")
    if not metadata.get("include_optional", True):
        command.append("--mainline-only")
    trace_sample = metadata.get("trace_sample")
    if trace_sample is not None:
        command.extend(["--trace-sample", str(trace_sample)])
    return " ".join(shlex.quote(part) for part in command)


def _format_content_validation(validation: Any) -> list[str]:
    if not isinstance(validation, dict):
        return ["未附内容校验输出。"]
    coverage = validation.get("3_0_coverage", validation)
    requirements = coverage.get("requirements", {}) if isinstance(coverage, dict) else {}
    lines = [
        f"覆盖门槛：{'通过' if coverage.get('ready') else '未通过/未判定'}",
        f"主线：{coverage.get('mainline_domain_count', '未记录')}；可选副本：{coverage.get('optional_domain_count', '未记录')}；双选项调查：{coverage.get('domains_with_dual_investigation', '未记录')}；事件卡：{coverage.get('event_card_count', '未记录')}；关系角色：{coverage.get('relationship_character_count', '未记录')}；可生成开局难度说明：{coverage.get('difficulty_summary_count', '未记录')} 个副本/难度组合。",
    ]
    if requirements:
        lines.extend(
            f"- {name}：{'通过' if passed else '未通过'}"
            for name, passed in requirements.items()
        )
    unreachable = coverage.get("unreachable_mainline_domains", [])
    if unreachable:
        lines.append("无法到达的主线：" + "、".join(str(item) for item in unreachable))
    missing_difficulty = coverage.get("missing_difficulty_summaries", [])
    if missing_difficulty:
        lines.append(
            "缺失或无法生成开局难度说明："
            + "、".join(str(item) for item in missing_difficulty)
        )
    missing_party_thresholds = coverage.get(
        "missing_difficulty_settlement_thresholds", []
    )
    if missing_party_thresholds:
        lines.append(
            "缺少团队个人结算资格说明："
            + "、".join(str(item) for item in missing_party_thresholds)
        )
    event_choices = coverage.get("latest_event_choices", {})
    if isinstance(event_choices, dict) and event_choices:
        lines.extend(
            [
                "最新总部事件卡与选项目录：",
                "| 事件卡 ID | 选项 ID |",
                "| --- | --- |",
            ]
        )
        for event_id, choice_ids in sorted(event_choices.items()):
            if not isinstance(choice_ids, list):
                continue
            lines.append(
                "| "
                + _markdown_cell(event_id)
                + " | "
                + _markdown_cell("、".join(str(choice_id) for choice_id in choice_ids) or "无有效选项")
                + " |"
            )
    validation_errors = validation.get("validation_errors", [])
    if isinstance(validation_errors, list) and validation_errors:
        lines.append("内容校验错误：")
        lines.extend(f"- {_markdown_cell(error)}" for error in validation_errors)
    return lines


def _format_regression_results(result: Any) -> list[str]:
    if not isinstance(result, dict):
        return ["未附自动化回归 JSON 结果。"]
    environment = result.get("environment", {})
    test_count = int(result.get("test_count", 0) or 0)
    recorded_case_count = int(
        result.get(
            "recorded_test_case_count",
            len(
                {
                    item.get("id")
                    for item in result.get("tests", [])
                    if isinstance(item, dict) and item.get("id")
                }
            ),
        )
        or 0
    )
    results_complete = test_count > 0 and recorded_case_count == test_count
    has_failure_counts = any(
        int(result.get(field, 0) or 0) > 0
        for field in ("failed", "errors", "unexpected_successes")
    )
    has_failed_records = any(
        isinstance(item, dict)
        and item.get("status")
        in {"failed", "failed_subtest", "error", "unexpected_success"}
        for item in result.get("tests", [])
    )
    inconsistent_success = (
        result.get("was_successful") is True
        and (has_failure_counts or has_failed_records)
    )
    if inconsistent_success:
        normalized_status = "结果不一致"
    elif not results_complete:
        normalized_status = "结果不完整"
    elif result.get("was_successful") is True:
        normalized_status = "通过"
    elif result.get("was_successful") is False:
        normalized_status = "未通过"
    else:
        normalized_status = "结果不完整"
    lines = [
        "环境："
        + f"Python {environment.get('python_version', '未记录')}；"
        + f"{environment.get('platform', '平台未记录')}；"
        + f"插件 {environment.get('plugin_version', '版本未记录')}。",
        f"结果：{normalized_status}；"
        f"测试 {test_count or '未记录'} 项，记录用例 {recorded_case_count} 项，通过 {result.get('passed', '未记录')}，"
        f"失败 {result.get('failed', '未记录')}，错误 {result.get('errors', '未记录')}，"
        f"跳过 {result.get('skipped', '未记录')}；耗时 {result.get('duration_seconds', '未记录')} 秒。"
    ]
    failures = [
        item
        for item in result.get("tests", [])
        if isinstance(item, dict)
        and item.get("status") not in {"passed", "skipped", "expected_failure"}
    ]
    if failures:
        lines.append("失败/错误用例：")
        for item in failures:
            lines.append(
                f"- {item.get('id', '未知用例')}（{item.get('status', '未知')}）"
            )
            details = item.get("details") or item.get("reason")
            if details:
                lines.extend(
                    f"  - {_markdown_cell(line)}"
                    for line in str(details).splitlines()[:8]
                )
    return lines


def _format_issue_ledger(ledger: Any) -> list[str]:
    if not isinstance(ledger, dict):
        return ["未附结构化缺陷与验收台账。"]
    issues = ledger.get("issues", [])
    if not isinstance(issues, list) or not issues:
        return ["缺陷台账为空或格式无效。"]
    rows = [
        "| 编号 | 严重度 | 状态 | 问题 | 修复/处置 | 验证状态 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        rows.append(
            "| "
            + " | ".join(
                _markdown_cell(issue.get(key, "未记录"))
                for key in (
                    "id",
                    "severity",
                    "status",
                    "title",
                    "fix",
                    "verification",
                )
            )
            + " |"
        )
    details: list[str] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        details.extend(
            [
                f"#### {issue.get('id', '未知问题')} · {issue.get('title', '未命名问题')}",
                "",
                f"严重度与状态：{_markdown_cell(issue.get('severity'))} · {_markdown_cell(issue.get('status'))}",
                "",
                f"复现：{_markdown_cell(issue.get('reproduction'))}",
                "",
                f"影响：{_markdown_cell(issue.get('impact'))}",
                "",
                f"修复/处置：{_markdown_cell(issue.get('fix'))}",
                "",
                f"验证：{_markdown_cell(issue.get('verification'))}",
                "",
                f"剩余证据：{_markdown_cell(issue.get('remaining_evidence'))}",
                "",
                f"来源：{_markdown_cell(issue.get('source'))}",
                "",
            ]
        )
    return [*rows, "", *details]


def _manual_evidence_files(entry: Any) -> list[str]:
    if not isinstance(entry, dict):
        return []
    raw_files = entry.get("evidence_files", [])
    if isinstance(raw_files, str):
        raw_files = [raw_files]
    if not isinstance(raw_files, list):
        return []
    files = []
    for raw_path in raw_files:
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        path = Path(raw_path)
        try:
            if path.is_file() and path.stat().st_size > 0:
                files.append(str(path.resolve()))
        except OSError:
            continue
    return files


def _format_acceptance_manifest(
    manifest: Any, current_plugin_version: str | None = None
) -> list[str]:
    if not isinstance(manifest, dict):
        return ["未附本地验收编排清单。"]

    manifest_version_matches = (
        current_plugin_version is None
        or manifest.get("plugin_version") == current_plugin_version
    )
    automated_status = manifest.get("automated_checks_status", "未记录")
    overall_status = manifest.get("overall_status", "未记录")
    if not manifest_version_matches:
        automated_status = "版本待验证"
        overall_status = "版本待验证"
    lines = [
        f"- 编排插件版本：`{_markdown_cell(manifest.get('plugin_version', '未记录'))}`",
        f"- 自动化状态：{_markdown_cell(automated_status)}；整体状态：{_markdown_cell(overall_status)}",
    ]
    if not manifest_version_matches:
        lines.append("- 清单版本与当前报告版本不符，人工通过状态不计入发布门槛。")
    if manifest.get("snapshot_phase") == "before_report_generation":
        lines.append("- 此处为报告生成前的验收阶段快照，不包含下方报告生成阶段的退出状态。")
    environment = manifest.get("python_version")
    if environment:
        lines.append(
            f"- 编排环境：Python `{_markdown_cell(environment)}`；平台 `{_markdown_cell(manifest.get('platform', '未记录'))}`。"
        )

    event_coverage = manifest.get("event_card_coverage")
    event_coverage_input = manifest.get("event_coverage_input")
    if isinstance(event_coverage_input, dict):
        lines.append(
            "- 附加事件覆盖战役证据："
            f"{_markdown_cell(event_coverage_input.get('status', '未记录'))}；"
            f"当前版本样本 {event_coverage_input.get('campaign_record_count', 0)} 条；"
            f"`{_markdown_cell(event_coverage_input.get('path', '未记录'))}`。"
        )
    if isinstance(event_coverage, dict):
        event_coverage_status = str(
            event_coverage.get("gate_status", event_coverage.get("status", "未记录"))
        )
        if not manifest_version_matches:
            event_coverage_status = "版本待验证"
        lines.append(
            f"- 事件卡实跑覆盖：{_markdown_cell(event_coverage_status)}；"
            f"{_markdown_cell(event_coverage.get('evidence', '无覆盖说明'))}。"
        )

    deadlock_batches = manifest.get("campaign_deadlock_metrics", [])
    if isinstance(deadlock_batches, list) and deadlock_batches:
        lines.extend(
            [
                "",
                "战役死机指标批次验收：",
                "| 批次 | 状态 | 样本覆盖 | 依据 | 问题样本 |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for batch in deadlock_batches:
            if not isinstance(batch, dict):
                continue
            failures = batch.get("failed_samples", [])
            failure_labels = []
            if isinstance(failures, list):
                for failure in failures:
                    if not isinstance(failure, dict):
                        continue
                    failure_labels.append(
                        f"{failure.get('sample', '未知')}：{failure.get('status', '未记录')}"
                    )
            recorded_samples = batch.get("recorded_samples", [])
            sample_coverage = (
                f"{len(recorded_samples)}/{batch.get('expected_samples', '未记录')}，索引 {recorded_samples}"
                if isinstance(recorded_samples, list)
                else "索引无效"
            )
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(value)
                    for value in (
                        batch.get("label", batch.get("mode", "未命名批次")),
                        batch.get("status", "未记录"),
                        sample_coverage,
                        batch.get("evidence", "无"),
                        "、".join(failure_labels) or "无",
                    )
                )
                + " |"
            )

    stages = manifest.get("stages", [])
    if isinstance(stages, list) and stages:
        lines.extend(
            [
                "",
                "| 阶段 | 状态 | 退出码 | 耗时秒 | 附件状态 | 错误日志 |",
                "| --- | --- | ---: | ---: | --- | --- |",
            ]
        )
        for stage in stages:
            if not isinstance(stage, dict):
                continue
            artifacts = stage.get("artifacts", [])
            artifact_states = stage.get("artifact_states", {})
            artifact_labels = []
            if not artifacts and isinstance(artifact_states, dict):
                artifacts = list(artifact_states)
            if isinstance(artifacts, list):
                for artifact in artifacts:
                    label = str(artifact)
                    if isinstance(artifact_states, dict) and artifact in artifact_states:
                        state = "已生成" if artifact_states[artifact] else "缺失"
                        label += f"（{state}）"
                    artifact_labels.append(label)
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(value)
                    for value in (
                        stage.get("name", "未命名阶段"),
                        stage.get("status", "未记录"),
                        f"exit {stage.get('exit_code', '未记录')}",
                        stage.get("duration_seconds", "未记录"),
                        "、".join(artifact_labels) or "无",
                        stage.get("stderr_path", "无"),
                    )
                )
                + " |"
            )
    else:
        lines.extend(["", "未记录阶段结果。"])

    manual_gates = manifest.get("manual_gates", {})
    if isinstance(manual_gates, dict) and manual_gates:
        lines.extend(["", "人工验收门槛："])
        for gate, status in manual_gates.items():
            if isinstance(status, list):
                rendered_status = "、".join(str(item) for item in status) or "无"
            elif isinstance(status, dict):
                rendered_status = str(status.get("status", "pending"))
                evidence_files = _manual_evidence_files(status)
                if rendered_status == "passed" and (
                    not manifest_version_matches or not evidence_files
                ):
                    rendered_status = "pending"
                evidence = "；".join(
                    ([str(status.get("note", "")).strip()]
                    if str(status.get("note", "")).strip()
                    else [])
                    + evidence_files
                )
                if evidence:
                    rendered_status += f"；证据：{_markdown_cell(evidence)}"
            else:
                rendered_status = str(status)
            lines.append(f"- {_markdown_cell(gate)}：{_markdown_cell(rendered_status)}")
    return lines


def _format_csv_evidence(
    rows: Any, metric_names: tuple[str, ...]
) -> list[str]:
    metadata = rows.get("metadata", {}) if isinstance(rows, dict) else {}
    if isinstance(rows, dict):
        rows = rows.get("rows", [])
    if not isinstance(rows, list) or not rows:
        return ["未附该项 CSV 模拟结果。"]
    has_party_size = any(
        isinstance(row, dict) and row.get("party_size") not in {None, ""}
        for row in rows
    )
    columns = [
        ("副本", "domain_id"),
        ("版本", "pack_version"),
        ("模式", "mode"),
    ]
    if has_party_size:
        columns.append(("队伍人数", "party_size"))
    columns.extend([("难度", "difficulty"), ("样本", "samples")])
    columns.extend((name, name) for name in metric_names)
    header = tuple(label for label, _key in columns)
    lines = []
    if metadata:
        lines.append(
            "模拟元数据："
            + "；".join(
                f"{_markdown_cell(key)}={_markdown_cell(value)}"
                for key, value in metadata.items()
            )
        )
    lines.extend(
        ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    )
    for row in rows:
        if not isinstance(row, dict):
            continue
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(row.get(key, "")) for _label, key in columns
            )
            + " |"
        )
    return lines


def _manual_gate_row(
    manual_gates: dict[str, Any] | None,
    gate_name: str,
    label: str,
    default_evidence: str,
) -> tuple[str, str, str]:
    gates = manual_gates if isinstance(manual_gates, dict) else {}
    entry = gates.get(gate_name, "pending")
    if isinstance(entry, dict):
        status = str(entry.get("status", "pending"))
        note = str(entry.get("note", "")).strip()
        evidence_files = _manual_evidence_files(entry)
        evidence = "；".join(([note] if note else []) + evidence_files)
    else:
        status = str(entry)
        evidence = ""
        evidence_files = []
    if status == "passed" and not evidence_files:
        status = "pending"
    display_status = {"passed": "通过", "failed": "未通过"}.get(status, "待验")
    return label, display_status, evidence or default_evidence


def _deadlock_metrics_gate(
    campaign: dict[str, Any], plugin_version: str
) -> tuple[str, str]:
    if campaign.get("plugin_version") != plugin_version:
        return "版本待验证", "样本版本与当前报告版本不一致"

    play_metrics = campaign.get("play_metrics")
    if not isinstance(play_metrics, dict):
        return "结果不完整", "缺少战役死机汇总指标"
    member_metrics = play_metrics.get("member_metrics")
    required_fields = ("deadlock_attempts", "deadlock_successful_pairs")
    if not isinstance(member_metrics, dict) or any(
        field not in play_metrics for field in required_fields
    ):
        return "结果不完整", "缺少样本总计或成员死机指标"

    aggregate_by_role: dict[str, dict[str, int]] = {}
    for role, member in member_metrics.items():
        if not isinstance(member, dict):
            return "结果不完整", f"成员 {role} 缺少死机指标"
        aggregate_by_role[str(role)] = {}
        for field in required_fields:
            value = member.get(field)
            if type(value) is not int or value < 0:
                return "结果不完整", f"成员 {role} 的 {field} 无效"
            aggregate_by_role[str(role)][field] = value
        if (
            aggregate_by_role[str(role)]["deadlock_successful_pairs"]
            > aggregate_by_role[str(role)]["deadlock_attempts"]
        ):
            return "结果不一致", f"成员 {role} 的死机成功对数多于尝试次数"

    sample_attempts = campaign.get("attempts", [])
    optional_results = campaign.get("optional_results", [])
    if not isinstance(sample_attempts, list) or not isinstance(optional_results, list):
        return "结果不完整", "主线或可选副本尝试列表无效"
    attempts = list(sample_attempts)
    for result in optional_results:
        if not isinstance(result, dict):
            return "结果不完整", "可选副本记录无效"
        optional_attempts = result.get("attempts", [])
        if not isinstance(optional_attempts, list):
            return "结果不完整", "可选副本尝试列表无效"
        attempts.extend(optional_attempts)

    attempt_totals_by_role: dict[str, Counter[str]] = {}
    for attempt in attempts:
        if not isinstance(attempt, dict) or not isinstance(attempt.get("members"), dict):
            return "结果不完整", "副本尝试缺少成员死机明细"
        for role, member in attempt["members"].items():
            if not isinstance(member, dict):
                return "结果不完整", f"副本尝试中的成员 {role} 记录无效"
            totals = attempt_totals_by_role.setdefault(str(role), Counter())
            for field in required_fields:
                value = member.get(field)
                if type(value) is not int or value < 0:
                    return "结果不完整", f"副本尝试中的成员 {role} 缺少有效的 {field}"
                totals[field] += value
            if member["deadlock_successful_pairs"] > member["deadlock_attempts"]:
                return "结果不一致", f"副本尝试中的成员 {role} 死机成功对数多于尝试次数"

    if attempts and set(aggregate_by_role) != set(attempt_totals_by_role):
        return "结果不一致", "成员死机汇总与逐次副本记录的成员集合不一致"
    for role in set(aggregate_by_role) | set(attempt_totals_by_role):
        member_totals = aggregate_by_role.get(role, {})
        attempt_totals = attempt_totals_by_role.get(role, Counter())
        if any(member_totals.get(field, 0) != attempt_totals[field] for field in required_fields):
            return "结果不一致", f"成员 {role} 的死机汇总与逐次副本记录不一致"

    for field in required_fields:
        value = play_metrics.get(field)
        if type(value) is not int or value < 0:
            return "结果不完整", f"样本总计的 {field} 无效"
        if value != sum(member[field] for member in aggregate_by_role.values()):
            return "结果不一致", f"样本总计的 {field} 与成员合计不一致"
    if play_metrics["deadlock_successful_pairs"] > play_metrics["deadlock_attempts"]:
        return "结果不一致", "样本死机成功对数多于尝试次数"
    return "通过", "样本总计、成员汇总和逐次副本记录一致"


def _deadlock_batch_metrics_gate(
    campaigns: list[dict[str, Any]], plugin_version: str
) -> tuple[str, str]:
    if not campaigns:
        return "待验", "未附持久战役样本"
    current_campaigns = [
        campaign
        for campaign in campaigns
        if campaign.get("plugin_version") == plugin_version
    ]
    if not current_campaigns:
        return "版本待验证", "批次中没有当前插件版本的战役样本"
    for campaign in current_campaigns:
        status, evidence = _deadlock_metrics_gate(campaign, plugin_version)
        if status != "通过":
            return status, evidence
    return "通过", f"已核对 {len(current_campaigns)} 个当前版本样本的逐局和成员死机指标"


def _event_card_branch_coverage_gate(
    content_validation: dict[str, Any] | None,
    branch_results: Any,
    plugin_version: str,
    campaign_records: list[dict[str, Any]] | None = None,
    campaign_mode: str | None = None,
) -> tuple[str, str]:
    if not isinstance(content_validation, dict):
        return "待验", "未附内容校验中的最新事件卡清单"
    if content_validation.get("plugin_version") != plugin_version:
        return "版本待验证", "内容清单版本与当前报告版本不一致"
    coverage = content_validation.get("3_0_coverage", content_validation)
    expected_ids = coverage.get("latest_event_ids") if isinstance(coverage, dict) else None
    if not isinstance(expected_ids, list) or not expected_ids:
        return "结果不完整", "内容清单缺少最新事件卡 ID"
    expected_ids = {str(event_id) for event_id in expected_ids if str(event_id)}
    if not expected_ids:
        return "结果不完整", "内容清单中的最新事件卡 ID 为空"
    raw_event_choices = coverage.get("latest_event_choices")
    if not isinstance(raw_event_choices, dict):
        return "结果不完整", "内容清单缺少最新事件卡选项 ID"
    missing_choice_catalogs = sorted(
        expected_ids - {str(event_id) for event_id in raw_event_choices}
    )
    if missing_choice_catalogs:
        return (
            "结果不完整",
            "缺少事件卡选项目录；内容清单缺少事件卡选项列表："
            + ", ".join(missing_choice_catalogs),
        )
    empty_choice_catalogs = sorted(
        str(event_id)
        for event_id in expected_ids
        if not isinstance(raw_event_choices.get(event_id), list)
        or not any(str(choice_id).strip() for choice_id in raw_event_choices[event_id])
    )
    if empty_choice_catalogs:
        return (
            "结果不完整",
            "事件卡没有有效选项：" + ", ".join(empty_choice_catalogs),
        )
    expected_choices = {
        (str(event_id), str(choice_id))
        for event_id, choices in raw_event_choices.items()
        if str(event_id) in expected_ids and isinstance(choices, list)
        for choice_id in choices
        if str(choice_id)
    }
    if not isinstance(branch_results, dict):
        return "待验", "未附事件分支覆盖 CSV"

    metadata = branch_results.get("metadata", {})
    if not isinstance(metadata, dict):
        return "结果不完整", "分支覆盖 CSV 元数据无效"
    if metadata.get("plugin_version") != plugin_version:
        return "版本待验证", "分支覆盖 CSV 版本与当前报告版本不一致"
    events_setting = str(metadata.get("include_events", "")).strip().casefold()
    if events_setting in {"false", "0", "no"}:
        return "未完成/待验", "分支覆盖模拟未启用每日事件"
    if events_setting not in {"true", "1", "yes"}:
        return "结果不完整", "分支覆盖 CSV 未记录是否启用每日事件"

    rows = branch_results.get("rows", [])
    if not isinstance(rows, list) or not rows:
        return "待验", "分支覆盖 CSV 没有样本行"
    observed_ids: set[str] = set()
    observed_choices: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            return "结果不完整", "分支覆盖 CSV 存在无效行"
        raw_choices = row.get("branch_choices_json", "")
        try:
            choices = json.loads(raw_choices) if isinstance(raw_choices, str) else raw_choices
        except json.JSONDecodeError:
            return "结果不完整", "分支覆盖 CSV 存在无效的 branch_choices_json"
        if not isinstance(choices, list):
            return "结果不完整", "分支覆盖 CSV 的 branch_choices_json 不是列表"
        for choice in choices:
            if not isinstance(choice, dict) or choice.get("type") != "daily_event":
                continue
            event_id = str(choice.get("parent_id", ""))
            if event_id not in expected_ids:
                continue
            observed_ids.add(event_id)
            choice_id = str(choice.get("choice_id", ""))
            if (event_id, choice_id) in expected_choices:
                observed_choices.add((event_id, choice_id))

    for campaign_record in campaign_records or []:
        if (
            not isinstance(campaign_record, dict)
            or campaign_record.get("record_type") != "campaign"
            or campaign_record.get("plugin_version") != plugin_version
            or campaign_mode is not None
            and campaign_record.get("mode") != campaign_mode
        ):
            continue
        recorded_attempts = campaign_record.get("attempts", [])
        if not isinstance(recorded_attempts, list):
            continue
        attempts = list(recorded_attempts)
        optional_results = campaign_record.get("optional_results", [])
        if isinstance(optional_results, list):
            for optional_result in optional_results:
                if isinstance(optional_result, dict):
                    optional_attempts = optional_result.get("attempts", [])
                    if isinstance(optional_attempts, list):
                        attempts.extend(optional_attempts)
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            choices = attempt.get("branch_choices", [])
            if not isinstance(choices, list):
                continue
            for choice in choices:
                if not isinstance(choice, dict) or choice.get("type") != "daily_event":
                    continue
                event_id = str(choice.get("parent_id", ""))
                choice_id = str(choice.get("choice_id", ""))
                if event_id in expected_ids:
                    observed_ids.add(event_id)
                if (event_id, choice_id) in expected_choices:
                    observed_choices.add((event_id, choice_id))

    missing_ids = sorted(expected_ids - observed_ids)
    missing_choices = sorted(expected_choices - observed_choices)
    if missing_ids or missing_choices:
        missing_parts = []
        if missing_ids:
            missing_parts.append("未抽到卡片：" + ", ".join(missing_ids))
        if missing_choices:
            missing_parts.append(
                "未执行选项："
                + ", ".join(f"{event_id}:{choice_id}" for event_id, choice_id in missing_choices)
            )
        return (
            "结果不完整",
            f"实跑观察到 {len(observed_ids)}/{len(expected_ids)} 张最新事件卡、"
            f"{len(observed_choices)}/{len(expected_choices)} 个最新选项；"
            + "；".join(missing_parts),
        )
    return (
        "通过",
        f"实跑覆盖 {len(expected_ids)}/{len(expected_ids)} 张最新事件卡，"
        f"{len(expected_choices)}/{len(expected_choices)} 个最新选项",
    )


def _format_branch_coverage_gate(
    content_validation: dict[str, Any] | None,
    branch_results: Any,
    plugin_version: str,
    campaign_records: list[dict[str, Any]] | None = None,
    campaign_mode: str | None = None,
) -> list[str]:
    status, evidence = _event_card_branch_coverage_gate(
        content_validation,
        branch_results,
        plugin_version,
        campaign_records,
        campaign_mode,
    )
    coverage = (
        content_validation.get("3_0_coverage", content_validation)
        if isinstance(content_validation, dict)
        else {}
    )
    raw_event_choices = (
        coverage.get("latest_event_choices", {})
        if isinstance(coverage, dict)
        else {}
    )
    if not isinstance(raw_event_choices, dict) or not raw_event_choices:
        return [f"事件卡选项覆盖：{status}；{evidence}"]

    observed_choices: set[tuple[str, str]] = set()

    def record_choices(choices: Any) -> None:
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict) or choice.get("type") != "daily_event":
                continue
            event_id = str(choice.get("parent_id", ""))
            choice_id = str(choice.get("choice_id", ""))
            if choice_id:
                observed_choices.add((event_id, choice_id))

    if isinstance(branch_results, dict):
        for row in branch_results.get("rows", []):
            if not isinstance(row, dict):
                continue
            raw_choices = row.get("branch_choices_json", "")
            try:
                choices = json.loads(raw_choices) if isinstance(raw_choices, str) else raw_choices
            except json.JSONDecodeError:
                continue
            record_choices(choices)
    for campaign_record in campaign_records or []:
        if (
            not isinstance(campaign_record, dict)
            or campaign_record.get("record_type") != "campaign"
            or campaign_record.get("plugin_version") != plugin_version
            or (campaign_mode is not None and campaign_record.get("mode") != campaign_mode)
        ):
            continue
        attempts = campaign_record.get("attempts", [])
        attempts = list(attempts) if isinstance(attempts, list) else []
        optional_results = campaign_record.get("optional_results", [])
        if isinstance(optional_results, list):
            for result in optional_results:
                if isinstance(result, dict) and isinstance(result.get("attempts"), list):
                    attempts.extend(result["attempts"])
        for attempt in attempts:
            if isinstance(attempt, dict):
                record_choices(attempt.get("branch_choices", []))

    lines = [
        f"事件卡选项覆盖：{status}；{evidence}",
        "| 事件卡 ID | 配置选项 | 实际观察到 | 尚未观察到 |",
        "| --- | --- | --- | --- |",
    ]
    for event_id, choice_ids in sorted(raw_event_choices.items()):
        if not isinstance(choice_ids, list):
            continue
        expected = {str(choice_id) for choice_id in choice_ids if str(choice_id)}
        observed = {
            choice_id
            for found_event_id, choice_id in observed_choices
            if found_event_id == str(event_id) and choice_id in expected
        }
        missing = sorted(expected - observed)
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(value)
                for value in (
                    event_id,
                    "、".join(sorted(expected)) or "无有效选项",
                    "、".join(sorted(observed)) or "无",
                    "、".join(missing) or "无",
                )
            )
            + " |"
        )
    return lines


def _acceptance_gate_rows(
    campaign: dict[str, Any],
    content_validation: dict[str, Any] | None,
    regression_results: dict[str, Any] | None,
    chapter_results: Any,
    balance_results: Any,
    replay_result: dict[str, Any] | None,
    issue_ledger: dict[str, Any] | None,
    plugin_version: str,
    batch_records: list[dict[str, Any]] | None = None,
    include_optional: bool = True,
    manual_gates: dict[str, Any] | None = None,
    branch_results: Any = None,
) -> list[str]:
    content = (
        content_validation.get("3_0_coverage", content_validation)
        if isinstance(content_validation, dict)
        else None
    )
    content_version_matches = (
        isinstance(content_validation, dict)
        and content_validation.get("plugin_version") == plugin_version
    )
    content_status = (
        "版本待验证"
        if content and not content_version_matches
        else "通过" if content and content.get("ready") is True
        else "未通过" if content and content.get("ready") is False
        else "待验"
    )
    regression_environment = (
        regression_results.get("environment", {})
        if isinstance(regression_results, dict)
        else {}
    )
    regression_version_matches = (
        regression_environment.get("plugin_version") == plugin_version
    )
    regression_count = int((regression_results or {}).get("test_count", 0) or 0)
    regression_case_count = int(
        (regression_results or {}).get(
            "recorded_test_case_count",
            len(
                {
                    item.get("id")
                    for item in (regression_results or {}).get("tests", [])
                    if isinstance(item, dict) and item.get("id")
                }
            ),
        )
        or 0
    )
    regression_complete = (
        regression_count > 0 and regression_case_count == regression_count
    )
    regression_has_failures = any(
        int((regression_results or {}).get(field, 0) or 0) > 0
        for field in ("failed", "errors", "unexpected_successes")
    ) or any(
        isinstance(item, dict)
        and item.get("status")
        in {"failed", "failed_subtest", "error", "unexpected_success"}
        for item in (regression_results or {}).get("tests", [])
    )
    regression_status = (
        "版本待验证"
        if regression_results and not regression_version_matches
        else "结果不一致"
        if regression_results
        and regression_results.get("was_successful") is True
        and regression_has_failures
        else "结果不完整"
        if regression_results and not regression_complete
        else "通过" if regression_results and regression_results.get("was_successful") is True
        else "未通过" if regression_results and regression_results.get("was_successful") is False
        else "待验"
    )
    campaign_version_matches = campaign.get("plugin_version") == plugin_version
    campaign_data_status = (
        "当前版本"
        if campaign_version_matches
        else "版本待验证"
    )
    deadlock_metrics_status, deadlock_metrics_evidence = _deadlock_metrics_gate(
        campaign, plugin_version
    )
    batch_campaigns = [
        record
        for record in (batch_records or [])
        if record.get("record_type") == "campaign"
        and record.get("mode") == campaign.get("mode")
    ]
    deadlock_batch_status, deadlock_batch_evidence = _deadlock_batch_metrics_gate(
        batch_campaigns, plugin_version
    )
    batch_versions_match = bool(batch_campaigns) and all(
        record.get("plugin_version") == plugin_version
        for record in batch_campaigns
    )
    batch_metadata = next(
        (
            record
            for record in (batch_records or [])
            if record.get("record_type") == "metadata"
        ),
        {},
    )
    declared_samples = int(batch_metadata.get("samples", 0) or 0)
    batch_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for record in batch_campaigns:
        group_key = (
            str(record.get("plugin_version", "未标记")),
            max(1, int(record.get("party_size", 1) or 1)),
        )
        batch_groups.setdefault(group_key, []).append(record)
    group_sample_indexes = {
        group_key: sorted(
            {
                int(record.get("sample", -1))
                for record in group_records
                if int(record.get("sample", -1)) >= 0
            }
        )
        for group_key, group_records in batch_groups.items()
    }
    recorded_sample_indexes = sorted(
        {index for indexes in group_sample_indexes.values() for index in indexes}
    )
    complete_group_count = sum(
        len(group_records) == declared_samples
        and group_sample_indexes[group_key] == list(range(declared_samples))
        for group_key, group_records in batch_groups.items()
    )
    batch_complete = (
        declared_samples > 0
        and bool(batch_groups)
        and complete_group_count == len(batch_groups)
    )
    batch_ascended = sum(
        record.get("ascended") is True and record.get("outcome") == "ascended"
        for record in batch_campaigns
    )
    batch_campaign_status = (
        "待验"
        if not batch_campaigns
        else "版本待验证"
        if not batch_versions_match
        else "结果不完整"
        if not batch_complete
        else "已附当前版本结果"
    )
    mainline_complete = (
        campaign.get("ascended") is True
        and int(campaign.get("mainline_completed", 0))
        >= int(campaign.get("mainline_expected", 0))
    )
    optional_results = campaign.get("optional_results", [])
    optional_complete = bool(optional_results) and all(
        isinstance(item, dict) and item.get("status") == "completed"
        for item in optional_results
    )
    if not include_optional:
        optional_status = "未纳入范围"
        optional_evidence = "本次模拟通过 --mainline-only 排除了可选副本"
    elif not mainline_complete:
        optional_status = "未进入/待验"
        optional_evidence = "指定样本尚未完成主线升格，未进入可选副本阶段"
    elif optional_complete:
        optional_status = "通过" if campaign_version_matches else "版本待验证"
        optional_evidence = f"已完成 {len(optional_results)} 个可选副本"
    else:
        optional_status = "未完成/待验"
        incomplete_ids = [
            str(item.get("domain_id", "未知副本"))
            for item in optional_results
            if isinstance(item, dict) and item.get("status") != "completed"
        ]
        optional_evidence = (
            f"未完成或未解锁：{', '.join(incomplete_ids)}"
            if incomplete_ids
            else "可选副本结果缺失"
        )
    replay_status = (
        "版本待验证"
        if replay_result
        and replay_result.get("plugin_version") != plugin_version
        else "通过" if replay_result and replay_result.get("ok") is True
        else "未通过" if replay_result and replay_result.get("ok") is False
        else _manual_gate_row(
            manual_gates, "live_replay", "动作重放", "未附回放结果"
        )[1]
    )
    chapter_rows = (
        chapter_results.get("rows", [])
        if isinstance(chapter_results, dict)
        else chapter_results
    )
    balance_rows = (
        balance_results.get("rows", [])
        if isinstance(balance_results, dict)
        else balance_results
    )
    chapter_version = (
        chapter_results.get("metadata", {}).get("plugin_version")
        if isinstance(chapter_results, dict)
        else None
    )
    chapter_metadata = (
        chapter_results.get("metadata", {})
        if isinstance(chapter_results, dict)
        else {}
    )
    balance_version = (
        balance_results.get("metadata", {}).get("plugin_version")
        if isinstance(balance_results, dict)
        else None
    )
    balance_metadata = (
        balance_results.get("metadata", {})
        if isinstance(balance_results, dict)
        else {}
    )
    chapter_status = (
        "待验"
        if not chapter_rows
        else "版本待验证"
        if chapter_version != plugin_version
        else "已附当前版本结果"
    )
    balance_status = (
        "待验"
        if not balance_rows
        else "版本待验证"
        if balance_version != plugin_version
        else "已附当前版本结果"
    )
    branch_rows = (
        branch_results.get("rows", [])
        if isinstance(branch_results, dict)
        else []
    )
    branch_metadata = (
        branch_results.get("metadata", {})
        if isinstance(branch_results, dict)
        else {}
    )
    branch_sample_values = {
        int(row.get("samples", 0) or 0)
        for row in branch_rows
        if isinstance(row, dict)
    }
    branch_status = (
        "待验"
        if not branch_rows
        else "版本待验证"
        if branch_metadata.get("plugin_version") != plugin_version
        else "结果不完整"
        if not branch_sample_values or 0 in branch_sample_values or len(branch_sample_values) != 1
        else "已附当前版本结果"
    )
    branch_evidence = (
        f"CSV 行 {len(branch_rows)}；每行样本数 {', '.join(str(value) for value in sorted(branch_sample_values)) or '未记录'}；"
        f"版本 {branch_metadata.get('plugin_version', '未标记')}"
        if branch_rows
        else "未附带分支覆盖 CSV"
    )
    event_card_coverage_status, event_card_coverage_evidence = (
        _event_card_branch_coverage_gate(
            content_validation,
            branch_results,
            plugin_version,
            batch_records,
            str(campaign.get("mode", "")),
        )
    )
    high_priority_issues = [
        issue
        for issue in (issue_ledger or {}).get("issues", [])
        if isinstance(issue, dict)
        and issue.get("severity") in {"P0", "P1"}
    ]
    high_priority_unverified = [
        issue
        for issue in high_priority_issues
        if issue.get("status") != "closed"
        or not str(issue.get("verification", "")).strip()
    ]
    ledger_version_matches = (
        isinstance(issue_ledger, dict)
        and issue_ledger.get("updated_for_plugin_version") == plugin_version
    )
    high_priority_status = (
        "待验"
        if not isinstance(issue_ledger, dict)
        else "台账待更新"
        if not ledger_version_matches
        else "未通过/待关闭或待证"
        if high_priority_unverified
        else "通过"
    )
    if not isinstance(issue_ledger, dict):
        high_priority_evidence = "未附缺陷台账"
    elif not ledger_version_matches:
        ledger_version = issue_ledger.get("updated_for_plugin_version", "未记录")
        high_priority_evidence = (
            f"台账记录版本 {ledger_version}，当前报告版本 {plugin_version}"
        )
    elif high_priority_unverified:
        open_ids = ", ".join(
            str(issue.get("id", "未知")) for issue in high_priority_unverified
        )
        high_priority_evidence = (
            f"未关闭或缺少验证证据的高优先级项 {len(high_priority_unverified)} 项：{open_ids}"
        )
    else:
        high_priority_evidence = "台账中的 P0/P1 均已关闭"
    rows = [
        (
            "战役模拟数据版本",
            campaign_data_status,
            f"样本版本 {campaign.get('plugin_version', '未标记')}，报告版本 {plugin_version}",
        ),
        (
            "死机尝试指标",
            deadlock_metrics_status,
            deadlock_metrics_evidence,
        ),
        (
            "死机批次指标",
            deadlock_batch_status,
            deadlock_batch_evidence,
        ),
        ("内容校验", content_status, "内容校验 JSON 附件" if content else "未附内容校验结果"),
        (
            "自动化回归",
            regression_status,
            f"结果版本 {regression_environment.get('plugin_version', '未标记')}，当前版本 {plugin_version}"
            if regression_results
            else "未附回归结果",
        ),
        ("P0/P1 缺陷关闭", high_priority_status, high_priority_evidence),
        (
            "指定样本主线至升格",
            "通过"
            if mainline_complete and campaign_version_matches
            else "版本待验证"
            if mainline_complete
            else "未完成/待验",
            f"本样本完成 {campaign.get('mainline_completed', 0)}/{campaign.get('mainline_expected', 0)} 章",
        ),
        (
            "持久战役批次覆盖",
            batch_campaign_status,
            f"升格样本 {batch_ascended}/{len(batch_campaigns)}；样本索引 {len(recorded_sample_indexes)}/{declared_samples or '未声明'}；"
            f"版本/队伍组 {len(batch_groups)}；完整组数 {complete_group_count}；"
            f"版本集合 {', '.join(sorted({str(item.get('plugin_version', '未标记')) for item in batch_campaigns})) or '无'}",
        ),
        ("可选副本", optional_status, optional_evidence),
        (
            "章节流程模拟",
            chapter_status,
            f"CSV 行数 {len(chapter_rows)}，版本 {chapter_version or '未标记'}，"
            f"Python {chapter_metadata.get('python_version', '未记录')}，"
            f"平台 {chapter_metadata.get('platform', '未记录')}，"
            f"因队伍规模限制跳过副本 {chapter_metadata.get('skipped_party_size_domains', '未记录')}"
            if chapter_rows
            else "未附章节模拟 CSV",
        ),
        (
            "遭遇平衡模拟",
            balance_status,
            f"CSV 行数 {len(balance_rows)}，版本 {balance_version or '未标记'}，"
            f"Python {balance_metadata.get('python_version', '未记录')}，"
            f"平台 {balance_metadata.get('platform', '未记录')}"
            if balance_rows
            else "未附遭遇模拟 CSV",
        ),
        (
            "实际分支覆盖",
            branch_status,
            branch_evidence,
        ),
        (
            "事件卡实跑覆盖",
            event_card_coverage_status,
            event_card_coverage_evidence,
        ),
        (
            "动作重放",
            replay_status,
            "回放 JSON 附件"
            if replay_result
            else _manual_gate_row(
                manual_gates, "live_replay", "动作重放", "未附回放结果"
            )[2],
        ),
        _manual_gate_row(
            manual_gates,
            "single_player_qq",
            "单人 QQ 实机",
            "本模拟报告不包含 QQ 客户端证据",
        ),
        _manual_gate_row(
            manual_gates,
            "team_qq",
            "团队 QQ 实机",
            "本模拟报告不包含真实多账号群聊证据",
        ),
        _manual_gate_row(
            manual_gates,
            "legacy_migration_and_rollback",
            "旧档升级与回滚",
            "需提供旧档迁移专门结果及备份证据",
        ),
        _manual_gate_row(
            manual_gates,
            "profile_v6_to_v7_event_log_retention",
            "profile v6→v7 简报记忆迁移",
            "需附 v6 旧档超过 30 条记录时的 v7 裁剪与备份证据",
        ),
        _manual_gate_row(
            manual_gates,
            "relationship_progression",
            "人物关系阶段与个人归属",
            "需核对关系阶段、内容门槛与团队成员个人档案证据",
        ),
    ]
    needs_review = [
        label
        for label, status, _evidence in rows
        if status not in {"通过", "已附当前版本结果", "未纳入范围"}
    ]
    if high_priority_unverified:
        readiness = "未就绪"
        readiness_evidence = "存在未关闭的 P0/P1 缺陷"
    elif needs_review:
        readiness = "未就绪"
        readiness_evidence = "待处理/待验门槛：" + "、".join(needs_review)
    else:
        readiness = "可进入验收评审"
        readiness_evidence = "本报告列出的自动化/模拟证据已齐备；仍需人工审阅接受结果"
    rows.append(("整体验收状态", readiness, readiness_evidence))
    lines = ["| 发布门槛 | 状态 | 依据 |", "| --- | --- | --- |"]
    lines.extend(
        "| " + " | ".join(_markdown_cell(value) for value in row) + " |"
        for row in rows
    )
    return lines


def render_campaign_report(
    records: list[dict[str, Any]],
    mode: str,
    sample: int,
    plugin_version: str = "未记录",
    content_validation: dict[str, Any] | None = None,
    regression_results: dict[str, Any] | None = None,
    chapter_results: list[dict[str, str]] | None = None,
    balance_results: list[dict[str, str]] | None = None,
    branch_results: Any = None,
    replay_result: dict[str, Any] | None = None,
    evidence_sources: dict[str, str] | None = None,
    issue_ledger: dict[str, Any] | None = None,
    acceptance_manifest: dict[str, Any] | None = None,
) -> str:
    """Render one selected campaign sample as a Markdown test report."""
    metadata = next(
        (record for record in records if record.get("record_type") == "metadata"), {}
    )
    campaign = next(
        (
            record
            for record in records
            if record.get("record_type") == "campaign"
            and record.get("mode") == mode
            and int(record.get("sample", -1)) == sample - 1
        ),
        None,
    )
    if campaign is None:
        raise ValueError(
            f"no campaign record found for mode={mode!r}, sample={sample}"
        )

    members = campaign.get("member_progress", {})
    simulation_setup = campaign.get("simulation_setup", [])
    optional_results = campaign.get("optional_results", [])
    optional_summary = [
        f"{item.get('domain_id', '未知')}：{item.get('status', '未记录')}"
        for item in optional_results
        if isinstance(item, dict)
    ]
    failures = _failure_records(campaign)
    lines = [
        f"# 《鬼域求生》3.0 战役模拟游玩报告",
        "",
        "> 本报告由本地脚本玩家和模拟数据库生成，用于玩法路径诊断。它不是 AstrBot/QQ 实机验收记录，也不代表自然玩家胜率。",
        "",
        "## 记录信息",
        "",
        f"- 插件版本：`{plugin_version}`",
        f"- 证据类型：持久档案战役模拟",
        f"- 模式：{_markdown_cell(mode)}，样本：{sample}",
        f"- 随机种子：`{_markdown_cell(_metadata_value(metadata, 'seed'))}`",
        f"- 难度：{_markdown_cell(campaign.get('difficulty'))}",
        f"- 参考策略：{_markdown_cell(_metadata_value(metadata, 'policy'))}",
        "",
        "## 运行环境与证据来源",
        "",
        f"- 模拟运行环境：Python `{_markdown_cell(metadata.get('python_version', '未记录'))}`；平台 `{_markdown_cell(metadata.get('platform', '未记录'))}`。",
        f"- 操作系统：`{_markdown_cell(platform.platform())}`",
        f"- Python：`{_markdown_cell(platform.python_version())}`",
        "- 最后两项为报告生成环境，与模拟运行环境分开记录。",
        "- 执行范围：本机 SQLite 脚本模拟；本次报告生成未启动或连接 AstrBot、QQ 适配器或群聊。",
        "- 输入证据：",
        *(
            [f"  - {name}：`{_markdown_cell(path)}`" for name, path in evidence_sources.items()]
            if evidence_sources
            else ["  - 未提供附件文件路径。"]
        ),
        "",
        "## 本地验收编排结果",
        "",
        *_format_acceptance_manifest(acceptance_manifest, plugin_version),
        "",
        "## 测试指令",
        "",
        "生成模拟数据的命令：",
        "",
        f"```bash\n{_simulation_command(metadata)}\n```",
        "",
        "生成本报告的命令：",
        "",
        "```bash\npython -m astrbot_plugin_ghost_domain.tools.campaign_report <campaign.jsonl> "
        f"--mode {shlex.quote(mode)} --sample {sample} "
        + (
            "--acceptance-manifest <acceptance_manifest.json> "
            if acceptance_manifest is not None
            else ""
        )
        + "--output <report.md>\n```",
        "",
        "M5/M6 验收指令清单（仅在附上对应结果文件时表示该项已运行）：",
        "",
        "```bash\n"
        "python -m astrbot_plugin_ghost_domain.tools.validate_content\n"
        "python astrbot_plugin_ghost_domain/tools/test_3_0.py --json-output work/3.0_regression_results.json\n"
        "python -m astrbot_plugin_ghost_domain.tools.smoke_canon\n"
        "python -m astrbot_plugin_ghost_domain.tools.chapter_sim --domain all --samples 20 --mode both --include-events --seed ghost-domain-3.0-release > work/3.0_chapter_sim_release.csv\n"
        "python -m astrbot_plugin_ghost_domain.tools.balance_sim --domain all --samples 30 --seed ghost-domain-3.0-release > work/3.0_balance_sim_release.csv\n"
        "python -m astrbot_plugin_ghost_domain.tools.replay_run <database.sqlite3> <run_id>\n"
        "```",
        "",
        "## 测试内容与结果",
        "",
        "### 持久战役样本汇总",
        "",
        *_campaign_batch_summary(records, mode, plugin_version),
        "",
        "### 当前指定样本",
        "",
        f"- 主线：{campaign.get('mainline_completed', 0)}/{campaign.get('mainline_expected', 0)} 章",
        f"- 升格：{'是' if campaign.get('ascended') else '否'}",
        f"- 总结果：{_markdown_cell(campaign.get('outcome'))}",
        f"- 终止原因：{_markdown_cell(campaign.get('stop_reason') or '无')}",
        f"- 尝试次数：{campaign.get('attempt_count', 0)}，行动：{campaign.get('total_actions', 0)}，休息：{campaign.get('total_rest_days', 0)} 天",
        f"- 分支阻断标记：{campaign.get('progression_blocked', False)}",
        "",
        "## 战役尝试与成员结算统计",
        "",
        *_format_play_metrics(campaign.get("play_metrics")),
        "",
        "## 缺陷与修复台账",
        "",
        (
            f"台账版本：`{_markdown_cell(issue_ledger.get('updated_for_plugin_version'))}`；"
            f"报告插件版本：`{_markdown_cell(plugin_version)}`。"
            if isinstance(issue_ledger, dict)
            else "未附带结构化缺陷台账。"
        ),
        "",
        *_format_issue_ledger(issue_ledger),
        "",
        "## 发布门槛证据状态",
        "",
        *_acceptance_gate_rows(
            campaign,
            content_validation,
            regression_results,
            chapter_results,
            balance_results,
            replay_result,
            issue_ledger,
            plugin_version,
            records,
            bool(metadata.get("include_optional", True)),
            acceptance_manifest.get("manual_gates", {})
            if isinstance(acceptance_manifest, dict)
            and acceptance_manifest.get("plugin_version") == plugin_version
            else None,
            branch_results=branch_results,
        ),
        "",
        "## 成员结算档案",
        "",
        "| 成员 | 主线章数 | 升格 | 永久驭鬼数 | 槽位 | 魂晶 | 游戏日 | 剩余寿命 |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
        *_format_member_progress(members),
        "",
        "## 逐章游玩记录",
        "",
        "| 副本 | 尝试 | 结果 | 完成 | 行动 | 休息 | 选择分支 |",
        "| --- | ---: | --- | --- | ---: | ---: | --- |",
        *_format_attempts(campaign.get("attempts", [])),
        "",
        "## 可选副本记录",
        "",
        *(optional_summary or ["本次未启用可选副本，或尚未进入可选副本阶段。"]),
        "",
        "## 发现问题与修复记录",
        "",
        *(
            failures
            or [
                "该样本的主线与已尝试可选副本均记录为完成。项目级未解决问题仍以附带的缺陷台账为准。"
            ]
        ),
        "",
        "本 JSONL 不记录代码修复事件。逐项缺陷、复现路径与修复说明应与仓库《3.0 本地实施与测试记录》合并审阅，不能从通关结果推断缺陷已关闭。",
        "",
        "## 验收证据附件",
        "",
        "### 内容校验",
        "",
        *_format_content_validation(content_validation),
        "",
        "### 自动化回归",
        "",
        *_format_regression_results(regression_results),
        "",
        "### 单章流程模拟",
        "",
        *_format_csv_evidence(
            chapter_results,
            (
                "completion_rate",
                "completion_95ci_low",
                "completion_95ci_high",
                "mean_actions_per_player",
                "mean_rest_days",
                "mean_soul_shards_delta_per_player",
            ),
        ),
        "",
        "### 遭遇平衡模拟",
        "",
        *_format_csv_evidence(
            balance_results,
            (
                "encounter_id",
                "battle_win_rate",
                "win_95ci_low",
                "win_95ci_high",
                "victory",
                "defeat",
                "retreated",
                "timeout",
            ),
        ),
        "",
        "### 分支覆盖模拟",
        "",
        *_format_branch_coverage_gate(
            content_validation,
            branch_results,
            plugin_version,
            records,
            mode,
        ),
        "",
        *_format_csv_evidence(
            branch_results,
            ("observed_branch_choices", "branch_choices_json", "completion_rate"),
        ),
        "",
        "### 动作回放",
        "",
        (
            f"结果：{'通过' if replay_result.get('ok') else '失败'}；"
            f"重放动作：{replay_result.get('replayed_actions', '未记录')}；"
            f"说明：{_markdown_cell(replay_result.get('reason', '未记录'))}。"
            if isinstance(replay_result, dict)
            else "未附动作回放结果。"
        ),
        "",
        "## 玩家指令与回复记录",
        "",
        *_format_player_journal(campaign.get("player_journal")),
        "",
        "## 模拟器固定输入",
        "",
        "以下是为了固定随机抽取和游戏日期而写入临时模拟档案的架构配置，不属于玩家实际输入：",
        "",
        *(
            [
                f"- {item.get('actor_role', '未知成员')}：游戏日期 `{item.get('fields', {}).get('game_date_override', '未记录')}`；事件随机种子 `{item.get('fields', {}).get('daily_event_seed', '未记录')}`。"
                for item in simulation_setup
                if isinstance(item, dict)
            ]
            or ["该样本没有附带模拟器档案配置记录。"]
        ),
        "",
        "## 已知问题与未覆盖范围",
        "",
        "- 自动策略仅模拟指定玩法策略，不能替代人工玩家路径或 QQ 客户端交互。",
        "- 本报告不验证 AstrBot 消息适配器、QQ 按钮渲染、真实多人账号协作或部署环境。",
        "- 除非另附对应证据，未执行的自动化测试、内容校验和回放验证均保持未验收状态。",
        "- 高优先级失败或未完成副本请以“发现问题与修复记录”、逐章结果和未完成成员摘要为准，不会自动视为通过。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="campaign_sim JSONL output")
    parser.add_argument("--mode", choices=("solo", "party"), required=True)
    parser.add_argument("--sample", type=int, default=1, help="one-based sample number")
    parser.add_argument("--output", type=Path, required=True, help="Markdown report path")
    parser.add_argument("--plugin-version", help="version label to include in the report")
    parser.add_argument("--content-validation", type=Path)
    parser.add_argument("--regression-results", type=Path)
    parser.add_argument("--chapter-results", type=Path)
    parser.add_argument("--balance-results", type=Path)
    parser.add_argument("--branch-results", type=Path)
    parser.add_argument("--replay-result", type=Path)
    parser.add_argument("--issue-ledger", type=Path)
    parser.add_argument("--acceptance-manifest", type=Path)
    arguments = parser.parse_args(argv)
    if arguments.sample < 1:
        parser.error("sample must be a positive one-based number")

    try:
        records = _read_jsonl(arguments.input)
        version = arguments.plugin_version or _read_plugin_version()
        content_validation = (
            _read_json_artifact(arguments.content_validation, allow_jsonl_prefix=True)
            if arguments.content_validation
            else None
        )
        regression_results = (
            _read_json_artifact(arguments.regression_results)
            if arguments.regression_results
            else None
        )
        chapter_results = (
            _read_csv_artifact(arguments.chapter_results)
            if arguments.chapter_results
            else None
        )
        balance_results = (
            _read_csv_artifact(arguments.balance_results)
            if arguments.balance_results
            else None
        )
        branch_results = (
            _read_csv_artifact(arguments.branch_results)
            if arguments.branch_results
            else None
        )
        replay_result = (
            _read_json_artifact(arguments.replay_result)
            if arguments.replay_result
            else None
        )
        issue_ledger = (
            _read_json_artifact(arguments.issue_ledger)
            if arguments.issue_ledger
            else None
        )
        acceptance_manifest = (
            _read_json_artifact(arguments.acceptance_manifest)
            if arguments.acceptance_manifest
            else None
        )
        report = render_campaign_report(
            records,
            arguments.mode,
            arguments.sample,
            version,
            content_validation,
            regression_results,
            chapter_results,
            balance_results,
            branch_results,
            replay_result,
            {
                "campaign JSONL": str(arguments.input),
                **(
                    {"content validation": str(arguments.content_validation)}
                    if arguments.content_validation
                    else {}
                ),
                **(
                    {"regression results": str(arguments.regression_results)}
                    if arguments.regression_results
                    else {}
                ),
                **(
                    {"chapter simulation CSV": str(arguments.chapter_results)}
                    if arguments.chapter_results
                    else {}
                ),
                **(
                    {"balance simulation CSV": str(arguments.balance_results)}
                    if arguments.balance_results
                    else {}
                ),
                **(
                    {"branch coverage CSV": str(arguments.branch_results)}
                    if arguments.branch_results
                    else {}
                ),
                **(
                    {"replay result": str(arguments.replay_result)}
                    if arguments.replay_result
                    else {}
                ),
                **(
                    {"issue ledger": str(arguments.issue_ledger)}
                    if arguments.issue_ledger
                    else {}
                ),
                **(
                    {"acceptance manifest snapshot": str(arguments.acceptance_manifest)}
                    if arguments.acceptance_manifest
                    else {}
                ),
            },
            issue_ledger,
            acceptance_manifest,
        )
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(report, encoding="utf-8")
    print(f"Campaign report written to {arguments.output}")
    return 0


def _read_plugin_version() -> str:
    metadata_path = Path(__file__).resolve().parents[1] / "metadata.yaml"
    try:
        metadata = metadata_path.read_text(encoding="utf-8")
    except OSError:
        return "未记录"
    match = re.search(r"^version:\s*([^\s#]+)", metadata, flags=re.MULTILINE)
    return match.group(1) if match else "未记录"


if __name__ == "__main__":
    raise SystemExit(main())

"""Run the local 3.0 acceptance matrix and collect a report without publishing.

This tool targets the source checkout containing it. It continues after a
stage fails, records each exit status and console log, then builds available
reports so failed checks remain visible. QQ and legacy-database acceptance
remain external/manual evidence and are never marked as passed here.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import platform
import sys
import time
import types
from pathlib import Path
from typing import Any, Callable


if not __package__:
    _source_root = Path(__file__).resolve().parents[1]
    _source_package = types.ModuleType("astrbot_plugin_ghost_domain")
    _source_package.__path__ = [str(_source_root)]
    sys.modules["astrbot_plugin_ghost_domain"] = _source_package
    __package__ = "astrbot_plugin_ghost_domain.tools"


def _install_source_package(plugin_root: Path) -> None:
    package_name = "astrbot_plugin_ghost_domain"
    package = types.ModuleType(package_name)
    package.__path__ = [str(plugin_root)]
    sys.modules[package_name] = package


def _run_stage(
    name: str,
    output_dir: Path,
    callback: Callable[[], int | None],
    artifacts: list[str] | None = None,
) -> dict[str, Any]:
    import io

    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    started = time.perf_counter()
    error_text = ""
    try:
        with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(
            stderr_buffer
        ):
            return_code = int(callback() or 0)
    except Exception as error:  # Preserve later evidence collection after a failed stage.
        return_code = 1
        error_text = f"{type(error).__name__}: {error}"
        stderr_buffer.write(error_text + "\n")
    elapsed = time.perf_counter() - started
    stdout_path = output_dir / f"{name}.stdout.log"
    stderr_path = output_dir / f"{name}.stderr.log"
    stdout_path.write_text(stdout_buffer.getvalue(), encoding="utf-8")
    stderr_path.write_text(stderr_buffer.getvalue(), encoding="utf-8")
    return {
        "name": name,
        "status": "passed" if return_code == 0 else "failed",
        "exit_code": return_code,
        "duration_seconds": round(elapsed, 3),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "artifacts": artifacts or [],
        "exception": error_text or None,
    }


def _capture_content_validation(
    plugin_root: Path, output_dir: Path, stage: dict[str, Any]
) -> Path:
    json_path = output_dir / "content_validation.json"
    stdout_path = Path(stage["stdout_path"])
    parsed: dict[str, Any] | None = None
    for line in stdout_path.read_text(encoding="utf-8").splitlines():
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            parsed = candidate
            break
    if parsed is None:
        parsed = {
            "plugin_version": _read_plugin_version(plugin_root),
            "3_0_coverage": {"ready": False, "requirements": {}},
            "validation_errors": Path(stage["stderr_path"])
            .read_text(encoding="utf-8")
            .splitlines(),
        }
    json_path.write_text(
        json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return json_path


def _read_plugin_version(plugin_root: Path) -> str:
    for line in (plugin_root / "metadata.yaml").read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip() == "version":
            return value.strip()
    return "unknown"


def _call_with_argv(
    function: Callable[..., int], arguments: list[str] | None = None
) -> int:
    previous_argv = sys.argv
    sys.argv = [previous_argv[0], *(arguments or [])]
    try:
        if arguments is None:
            return int(function() or 0)
        return int(function(arguments) or 0)
    finally:
        sys.argv = previous_argv


def _call_noarg_cli_with_argv(
    function: Callable[[], int], arguments: list[str]
) -> int:
    previous_argv = sys.argv
    sys.argv = [previous_argv[0], *arguments]
    try:
        return int(function() or 0)
    finally:
        sys.argv = previous_argv


def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _campaign_deadlock_gate_results(
    campaign_runs: list[tuple[str, str, Path]],
    plugin_version: str,
    expected_samples: int,
) -> tuple[bool, list[dict[str, Any]]]:
    """Validate per-sample deadlock metrics for every campaign batch."""
    from .campaign_report import _deadlock_metrics_gate

    results: list[dict[str, Any]] = []
    all_passed = True
    for mode, label, path in campaign_runs:
        failed_samples: list[dict[str, Any]] = []
        recorded_samples: list[int] = []
        metadata_samples = 0
        metadata_version = ""
        try:
            records = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except (OSError, json.JSONDecodeError) as error:
            results.append(
                {
                    "mode": mode,
                    "label": label,
                    "path": str(path),
                    "status": "failed_or_incomplete",
                    "expected_samples": expected_samples,
                    "recorded_samples": [],
                    "failed_samples": [],
                    "evidence": f"无法读取完整战役 JSONL：{error}",
                }
            )
            all_passed = False
            continue

        campaigns = []
        metadata_records = []
        for record in records:
            if not isinstance(record, dict):
                failed_samples.append(
                    {
                        "sample": "unknown",
                        "status": "结果不完整",
                        "evidence": "JSONL 中存在非对象记录",
                    }
                )
                continue
            if record.get("record_type") == "metadata":
                metadata_records.append(record)
            elif record.get("record_type") == "campaign":
                campaigns.append(record)

        if metadata_records:
            metadata = metadata_records[0]
            try:
                metadata_samples = int(metadata.get("samples", 0) or 0)
            except (TypeError, ValueError):
                metadata_samples = -1
            metadata_version = str(metadata.get("plugin_version", ""))
        if len(metadata_records) != 1:
            failed_samples.append(
                {
                    "sample": "metadata",
                    "status": "结果不完整",
                    "evidence": f"期望 1 条批次元数据，实际 {len(metadata_records)} 条",
                }
            )

        if metadata_samples != expected_samples:
            failed_samples.append(
                {
                    "sample": "coverage",
                    "status": "结果不完整",
                    "evidence": f"声明样本数 {metadata_samples}，预期 {expected_samples}",
                }
            )
        if metadata_version != plugin_version:
            failed_samples.append(
                {
                    "sample": "version",
                    "status": "版本待验证",
                    "evidence": f"批次元数据版本 {metadata_version or '未记录'}，当前版本 {plugin_version}",
                }
            )
        for campaign in campaigns:
            sample = campaign.get("sample", "unknown")
            if campaign.get("mode") != mode:
                failed_samples.append(
                    {
                        "sample": sample,
                        "status": "结果不一致",
                        "evidence": f"样本模式 {campaign.get('mode', '未记录')}，批次模式 {mode}",
                    }
                )
            if type(sample) is not int or sample < 0:
                failed_samples.append(
                    {
                        "sample": sample,
                        "status": "结果不完整",
                        "evidence": "样本索引缺失或无效",
                    }
                )
            else:
                recorded_samples.append(sample)
            status, evidence = _deadlock_metrics_gate(campaign, plugin_version)
            if status != "通过":
                failed_samples.append(
                    {"sample": sample, "status": status, "evidence": evidence}
                )

        expected_indexes = list(range(expected_samples))
        if len(campaigns) != expected_samples or sorted(recorded_samples) != expected_indexes:
            failed_samples.append(
                {
                    "sample": "coverage",
                    "status": "结果不完整",
                    "evidence": (
                        f"战役记录 {len(campaigns)}/{expected_samples}，"
                        f"样本索引 {sorted(recorded_samples)}，预期 {expected_indexes}"
                    ),
                }
            )

        status = "passed" if not failed_samples else "failed_or_incomplete"
        all_passed = all_passed and status == "passed"
        results.append(
            {
                "mode": mode,
                "label": label,
                "path": str(path),
                "status": status,
                "expected_samples": expected_samples,
                "recorded_samples": sorted(recorded_samples),
                "failed_samples": failed_samples,
                "evidence": (
                    f"{len(campaigns)} 个当前版本样本的死机指标、成员汇总和样本索引一致"
                    if status == "passed"
                    else f"发现 {len(failed_samples)} 项指标或覆盖问题"
                ),
            }
        )
    return all_passed, results


def _event_card_coverage_result(
    content_validation: Any,
    branch_results: Any,
    plugin_version: str,
    expected_samples: int | None = None,
    campaign_records: list[dict[str, Any]] | None = None,
) -> tuple[bool, dict[str, str]]:
    """Adapt event-card branch coverage to the acceptance manifest contract."""
    from .campaign_report import _event_card_branch_coverage_gate

    gate_status, evidence = _event_card_branch_coverage_gate(
        content_validation,
        branch_results,
        plugin_version,
        campaign_records,
    )
    if expected_samples is not None and isinstance(branch_results, dict):
        metadata = branch_results.get("metadata", {})
        try:
            declared_samples = int(metadata.get("samples_per_row", 0) or 0)
            row_sample_counts = {
                int(row.get("samples", 0) or 0)
                for row in branch_results.get("rows", [])
                if isinstance(row, dict)
            }
        except (TypeError, ValueError):
            declared_samples = 0
            row_sample_counts = set()
        if declared_samples != expected_samples or row_sample_counts != {expected_samples}:
            sample_evidence = (
                f"事件分支样本数不符；声明 {declared_samples}，"
                f"CSV 行样本数 {sorted(row_sample_counts)}，预期 {expected_samples}"
            )
            if gate_status == "通过":
                gate_status = "结果不完整"
                evidence = sample_evidence
            else:
                evidence = f"{evidence}；{sample_evidence}"
    passed = gate_status == "通过"
    return passed, {
        "status": "passed" if passed else "failed_or_incomplete",
        "gate_status": gate_status,
        "evidence": evidence,
    }


def _manual_gate_results(
    evidence: Any,
    plugin_version: str,
    evidence_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    gate_names = (
        "single_player_qq",
        "team_qq",
        "legacy_migration_and_rollback",
        "profile_v6_to_v7_event_log_retention",
        "relationship_progression",
        "live_replay",
    )
    evidence_object = evidence if isinstance(evidence, dict) else {}
    version_matches = evidence_object.get("plugin_version") == plugin_version
    results: dict[str, dict[str, Any]] = {}
    for gate_name in gate_names:
        entry = evidence_object.get(gate_name, {})
        entry = entry if isinstance(entry, dict) else {}
        status = str(entry.get("status", "pending"))
        note = str(entry.get("note", "")).strip()
        raw_files = entry.get("evidence_files", [])
        if isinstance(raw_files, str):
            raw_files = [raw_files]
        evidence_files = []
        if isinstance(raw_files, list):
            for raw_path in raw_files:
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                path = Path(raw_path)
                if not path.is_absolute() and evidence_root is not None:
                    path = evidence_root / path
                try:
                    if path.is_file() and path.stat().st_size > 0:
                        evidence_files.append(str(path.resolve()))
                except OSError:
                    continue
        if status not in {"passed", "failed", "pending"}:
            status = "pending"
        if status != "pending" and (not evidence_files or not version_matches):
            status = "pending"
            if not evidence_files:
                note = note or "未找到有效的本地证据文件"
            elif not version_matches:
                note = f"证据版本与当前插件版本 {plugin_version} 不一致"
        if not note and not evidence_files:
            note = "未附人工验收证据"
        results[gate_name] = {
            "status": status,
            "note": note,
            "evidence_files": evidence_files,
            "evidence": "；".join(([note] if note else []) + evidence_files),
        }
    return results


def _overall_status(
    automated_checks_passed: bool, manual_gates: dict[str, Any]
) -> str:
    if not automated_checks_passed:
        return "failed_or_incomplete"
    if any(
        isinstance(manual_gates.get(name), dict)
        and manual_gates[name].get("status") == "failed"
        for name in (
            "single_player_qq",
            "team_qq",
            "legacy_migration_and_rollback",
            "profile_v6_to_v7_event_log_retention",
            "relationship_progression",
            "live_replay",
        )
    ):
        return "manual_gates_failed"
    required_gates_passed = all(
        isinstance(manual_gates.get(name), dict)
        and manual_gates[name].get("status") == "passed"
        and bool(manual_gates[name].get("evidence_files"))
        for name in (
            "single_player_qq",
            "team_qq",
            "legacy_migration_and_rollback",
            "profile_v6_to_v7_event_log_retention",
            "relationship_progression",
            "live_replay",
        )
    )
    unresolved_priorities = manual_gates.get("open_priority_issue_ids", [])
    if required_gates_passed and not unresolved_priorities:
        return "passed"
    return "automated_checks_passed_manual_gates_pending"


def _campaign_sim_arguments(
    mode: str,
    party_size: int,
    sample_count: int,
    seed: str,
    max_attempts_per_domain: int,
) -> list[str]:
    """Build valid campaign_sim CLI arguments for solo or party mode."""
    arguments = [
        "--samples", str(sample_count),
        "--mode", mode,
        "--seed", seed,
        "--max-attempts-per-domain", str(max_attempts_per_domain),
        "--trace-sample", "1",
    ]
    if mode == "party":
        arguments.extend(["--party-size", str(party_size)])
    return arguments


def _read_event_coverage_campaigns(
    path: Path, plugin_version: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read current-version persistent campaign records for event coverage."""
    records: list[dict[str, Any]] = []
    metadata: dict[str, Any] = {}
    malformed_lines: list[int] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            malformed_lines.append(line_number)
            continue
        if not isinstance(record, dict):
            malformed_lines.append(line_number)
            continue
        if record.get("record_type") == "metadata":
            metadata = record
        elif record.get("record_type") == "campaign":
            records.append(record)

    record_versions = {
        str(record.get("plugin_version", "")) for record in records
    }
    metadata_version = str(metadata.get("plugin_version", ""))
    version_matches = (
        metadata_version == plugin_version
        and bool(records)
        and record_versions == {plugin_version}
    )
    status = (
        "loaded"
        if version_matches and not malformed_lines
        else "incomplete"
        if version_matches
        else "version_mismatch"
    )
    return records, {
        "path": str(path.resolve()),
        "status": status,
        "metadata_plugin_version": metadata_version or "未记录",
        "record_versions": sorted(record_versions),
        "campaign_record_count": len(records),
        "malformed_lines": malformed_lines,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("work/3.0_acceptance_release"),
        help="directory for logs, simulation results, and generated reports",
    )
    parser.add_argument("--chapter-samples", type=int, default=20)
    parser.add_argument("--branch-samples", type=int, default=50)
    parser.add_argument("--campaign-samples", type=int, default=20)
    parser.add_argument("--balance-samples", type=int, default=30)
    parser.add_argument("--max-attempts-per-domain", type=int, default=3)
    parser.add_argument("--replay-database", type=Path)
    parser.add_argument("--replay-run-id")
    parser.add_argument(
        "--manual-evidence",
        type=Path,
        help="JSON file with versioned QQ and legacy-migration acceptance evidence",
    )
    parser.add_argument(
        "--event-coverage-jsonl",
        type=Path,
        help="additional current-version persistent campaign JSONL used for event-card coverage",
    )
    arguments = parser.parse_args(argv)
    if min(
        arguments.chapter_samples,
        arguments.branch_samples,
        arguments.campaign_samples,
        arguments.balance_samples,
        arguments.max_attempts_per_domain,
    ) < 1:
        parser.error("sample counts and max-attempts-per-domain must be positive")
    if bool(arguments.replay_database) != bool(arguments.replay_run_id):
        parser.error("replay-database and replay-run-id must be provided together")
    manual_evidence: dict[str, Any] = {}
    if arguments.manual_evidence:
        try:
            manual_evidence = json.loads(
                arguments.manual_evidence.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as error:
            parser.error(f"unable to read manual-evidence JSON: {error}")
        if not isinstance(manual_evidence, dict):
            parser.error("manual-evidence JSON must contain an object")

    plugin_root = Path(__file__).resolve().parents[1]
    output_dir = arguments.output_dir
    if not output_dir.is_absolute():
        output_dir = plugin_root / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    _install_source_package(plugin_root)

    from . import balance_sim, campaign_report, campaign_sim, chapter_sim
    from . import replay_run, smoke_canon, test_3_0, validate_content

    version = _read_plugin_version(plugin_root)
    manual_evidence_root = (
        arguments.manual_evidence.resolve().parent
        if arguments.manual_evidence
        else None
    )
    manual_gates = _manual_gate_results(
        manual_evidence, version, manual_evidence_root
    )
    manifest: dict[str, Any] = {
        "plugin_version": version,
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "output_dir": str(output_dir),
        "stages": [],
        "reports": [],
    }
    if arguments.manual_evidence:
        manifest["manual_evidence_path"] = str(arguments.manual_evidence)

    def run_stage(
        name: str,
        callback: Callable[[], int | None],
        artifacts: list[str] | None = None,
        stdout_artifact: Path | None = None,
    ) -> dict[str, Any]:
        stage = _run_stage(name, output_dir, callback, artifacts)
        if stdout_artifact is not None:
            stdout_artifact.parent.mkdir(parents=True, exist_ok=True)
            stdout_artifact.write_text(
                Path(stage["stdout_path"]).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        stage["artifact_states"] = {
            artifact: Path(artifact).is_file()
            for artifact in stage.get("artifacts", [])
        }
        manifest["stages"].append(stage)
        return stage

    content_stage = run_stage(
        "content_validation",
        validate_content.main,
        [str(output_dir / "content_validation.json")],
    )
    content_json = _capture_content_validation(plugin_root, output_dir, content_stage)
    content_stage["artifacts"] = [str(content_json)]
    content_stage["artifact_states"] = {str(content_json): content_json.is_file()}

    regression_json = output_dir / "regression_results.json"
    run_stage(
        "regression_suite",
        lambda: _call_noarg_cli_with_argv(
            test_3_0.main, ["--json-output", str(regression_json)]
        ),
        [str(regression_json)],
    )

    run_stage("smoke_canon", smoke_canon.main)

    chapter_csv = output_dir / "chapter_results.csv"
    run_stage(
        "chapter_simulation",
        lambda: _call_with_argv(
            chapter_sim.main,
            [
                "--domain", "all",
                "--samples", str(arguments.chapter_samples),
                "--mode", "both",
                "--include-events",
                "--seed", "ghost-domain-3.0-acceptance-chapters",
            ],
        ),
        [str(chapter_csv)],
        stdout_artifact=chapter_csv,
    )

    branch_csv = output_dir / "branch_coverage.csv"
    run_stage(
        "branch_coverage_simulation",
        lambda: _call_with_argv(
            chapter_sim.main,
            [
                "--domain", "all",
                "--samples", str(arguments.branch_samples),
                "--mode", "both",
                "--include-events",
                "--seed", "ghost-domain-3.0-acceptance-branches",
            ],
        ),
        [str(branch_csv)],
        stdout_artifact=branch_csv,
    )
    party4_csv = output_dir / "party4_chapter_results.csv"
    run_stage(
        "party4_chapter_simulation",
        lambda: _call_with_argv(
            chapter_sim.main,
            [
                "--domain", "all",
                "--samples", str(arguments.chapter_samples),
                "--mode", "party",
                "--party-size", "4",
                "--include-events",
                "--seed", "ghost-domain-3.0-acceptance-party4",
            ],
        ),
        [str(party4_csv)],
        stdout_artifact=party4_csv,
    )

    balance_csv = output_dir / "balance_results.csv"
    run_stage(
        "balance_simulation",
        lambda: _call_with_argv(
            balance_sim.main,
            [
                "--domain", "all",
                "--samples", str(arguments.balance_samples),
                "--seed", "ghost-domain-3.0-acceptance-balance",
            ],
        ),
        [str(balance_csv)],
        stdout_artifact=balance_csv,
    )

    campaign_runs: list[tuple[str, str, Path]] = []
    campaign_specs = (
        ("solo", 1, "ghost-domain-3.0-acceptance-solo"),
        ("party", 2, "ghost-domain-3.0-acceptance-party2"),
        ("party", 4, "ghost-domain-3.0-acceptance-party4"),
    )
    for mode, party_size, seed in campaign_specs:
        label = "solo" if mode == "solo" else f"party{party_size}"
        jsonl_path = output_dir / f"campaign_{label}.jsonl"
        run_stage(
            f"campaign_{label}",
            lambda mode=mode, party_size=party_size, seed=seed: _call_with_argv(
                campaign_sim.main,
                _campaign_sim_arguments(
                    mode,
                    party_size,
                    arguments.campaign_samples,
                    seed,
                    arguments.max_attempts_per_domain,
                ),
            ),
            [str(jsonl_path)],
            stdout_artifact=jsonl_path,
        )
        campaign_runs.append((mode, label, jsonl_path))

    try:
        content_validation_result = json.loads(
            content_json.read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        content_validation_result = None
    try:
        branch_coverage_result = campaign_report._read_csv_artifact(branch_csv)
    except (OSError, ValueError):
        branch_coverage_result = None
    campaign_records_for_event_coverage = []
    for _mode, _label, campaign_path in campaign_runs:
        try:
            campaign_lines = campaign_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in campaign_lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                campaign_records_for_event_coverage.append(record)
    if arguments.event_coverage_jsonl:
        event_coverage_path = arguments.event_coverage_jsonl.resolve()
        try:
            event_coverage_records, event_coverage_input = (
                _read_event_coverage_campaigns(event_coverage_path, version)
            )
        except (OSError, UnicodeDecodeError) as error:
            event_coverage_records = []
            event_coverage_input = {
                "path": str(event_coverage_path),
                "status": "unavailable",
                "error": str(error),
                "campaign_record_count": 0,
            }
        manifest["event_coverage_input"] = event_coverage_input
        if event_coverage_input.get("status") == "loaded":
            campaign_records_for_event_coverage.extend(event_coverage_records)
    event_card_coverage_passed, event_card_coverage = (
        _event_card_coverage_result(
            content_validation_result,
            branch_coverage_result,
            version,
            arguments.branch_samples,
            campaign_records_for_event_coverage,
        )
    )
    manifest["event_card_coverage"] = event_card_coverage

    campaign_deadlock_metrics_passed, campaign_deadlock_metrics = (
        _campaign_deadlock_gate_results(
            campaign_runs, version, arguments.campaign_samples
        )
    )
    manifest["campaign_deadlock_metrics"] = campaign_deadlock_metrics

    replay_result_path: Path | None = None
    if arguments.replay_database and arguments.replay_run_id:
        replay_result_path = output_dir / "replay_result.json"

        def replay() -> int:
            result = replay_run.replay_run(
                arguments.replay_database,
                arguments.replay_run_id,
                plugin_root / "content" / "packs",
            )
            result["plugin_version"] = version
            replay_result_path.write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return 0 if result.get("ok") else 1

        run_stage("action_replay", replay, [str(replay_result_path)])

    report_paths = [
        str(output_dir / f"campaign_{label}_sample_1.md")
        for _mode, label, _jsonl_path in campaign_runs
    ]
    manifest["reports"] = report_paths
    try:
        ledger = json.loads(
            (plugin_root / "docs" / "3.0缺陷与验收台账.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, json.JSONDecodeError):
        ledger = {}
    unresolved_priority_issues = [
        str(issue.get("id", "unknown"))
        for issue in ledger.get("issues", [])
        if isinstance(issue, dict)
        and issue.get("severity") in {"P0", "P1"}
        and (
            issue.get("status") != "closed"
            or not str(issue.get("verification", "")).strip()
        )
    ]
    replay_gate_status = "pending"
    if replay_result_path:
        if replay_result_path.is_file():
            try:
                replay_payload = json.loads(
                    replay_result_path.read_text(encoding="utf-8")
                )
                replay_gate_status = (
                    "passed" if replay_payload.get("ok") is True else "failed"
                )
            except (OSError, json.JSONDecodeError):
                replay_gate_status = "failed"
        else:
            replay_gate_status = "failed"
    automated_checks_passed = all(
        stage["status"] == "passed" for stage in manifest["stages"]
    ) and campaign_deadlock_metrics_passed and event_card_coverage_passed
    manifest["automated_checks_status"] = (
        "passed" if automated_checks_passed else "failed_or_incomplete"
    )
    manual_gates["open_priority_issue_ids"] = unresolved_priority_issues
    if replay_result_path:
        manual_gates["live_replay"] = {
            "status": replay_gate_status,
            "evidence": str(replay_result_path),
        }
    manifest["manual_gates"] = manual_gates
    manifest["overall_status"] = _overall_status(
        automated_checks_passed, manual_gates
    )
    report_manifest_path = output_dir / "acceptance_manifest_report_snapshot.json"
    manifest["report_manifest_snapshot"] = str(report_manifest_path)
    _write_manifest(
        report_manifest_path,
        {**manifest, "snapshot_phase": "before_report_generation"},
    )

    for mode, label, jsonl_path in campaign_runs:
        sample = 1
        report_path = output_dir / f"campaign_{label}_sample_{sample}.md"
        mode_chapter_csv = party4_csv if label == "party4" else chapter_csv
        report_arguments = [
            str(jsonl_path),
            "--mode", mode,
            "--sample", str(sample),
            "--content-validation", str(content_json),
            "--regression-results", str(regression_json),
            "--chapter-results", str(mode_chapter_csv),
            "--balance-results", str(balance_csv),
            "--branch-results", str(branch_csv),
            "--issue-ledger", str(plugin_root / "docs" / "3.0缺陷与验收台账.json"),
            "--acceptance-manifest", str(report_manifest_path),
            "--output", str(report_path),
        ]
        if replay_result_path:
            report_arguments.extend(["--replay-result", str(replay_result_path)])
        run_stage(
            f"report_{label}_sample_{sample}",
            lambda report_arguments=report_arguments: _call_with_argv(
                campaign_report.main, report_arguments
            ),
            [str(report_path)],
        )
        report_paths.append(str(report_path))

    manifest["reports"] = report_paths
    automated_checks_passed = all(
        stage["status"] == "passed" for stage in manifest["stages"]
    ) and campaign_deadlock_metrics_passed and event_card_coverage_passed
    manifest["automated_checks_status"] = (
        "passed" if automated_checks_passed else "failed_or_incomplete"
    )
    manifest["overall_status"] = _overall_status(
        automated_checks_passed, manifest["manual_gates"]
    )
    manifest_path = output_dir / "acceptance_manifest.json"
    _write_manifest(manifest_path, manifest)
    print(
        json.dumps(
            {
                "overall_status": manifest["overall_status"],
                "automated_checks_status": manifest["automated_checks_status"],
                "stage_count": len(manifest["stages"]),
                "failed_stages": [
                    stage["name"]
                    for stage in manifest["stages"]
                    if stage["status"] != "passed"
                ],
                "reports": report_paths,
                "manifest": str(manifest_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if manifest["overall_status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())

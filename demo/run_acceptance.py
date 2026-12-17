#!/usr/bin/env python3
"""Run the acceptance criteria and record the ACTUAL results as evidence for the review.

Each acceptance criterion is proven by named tests that build real git repositories and run the same
scripts CI runs. This runner executes them, records pass/fail per test and per criterion, and writes:

    <out>/acceptance-results.md     human-readable evidence table for the review
    <out>/acceptance-results.json   machine-readable copy (commit, environment, per-test outcome)
    <out>/junit.xml                 raw pytest output

Usage:
    python demo/run_acceptance.py [--out acceptance-evidence]

Exit code: 0 when every automated criterion passed, 1 otherwise. Criteria marked MANUAL are listed for
sign-off in the review and are never reported as passed by this script.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import platform
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

H = "test_governance_hardening.py::"
R = "test_release_validator.py::"
U = "test_uat_validation.py::"
C = "test_client_process.py::"
K = "test_hook_reliability.py::"
G = "test_central_governance.py::"
V = "test_reverse_merge.py::"
I = "test_release_integrity.py::"
T = "test_traceability.py::"
MC = "test_multi_clone.py::"
FM = "test_failure_modes.py::"
SH = "test_security_hardening.py::"

CRITERIA: list[dict] = [
    {"id": "A1", "title": "UAT-approved code is preserved and every approved feature reaches the release",
     "tests": [R + "test_valid_release_is_approved_and_proof_holds", R + "test_missing_approved_feature_blocks",
               H + "test_multi_team_release_contains_exactly_the_approved_features"]},
    {"id": "A2", "title": "No failed, pending, revoked, unselected or cherry-picked unapproved change reaches the release",
     "tests": [R + "test_scenario_a_contaminated_release_is_blocked", R + "test_rejected_feature_listed_as_approved_is_blocked",
               R + "test_registry_failed_feature_is_auto_rejected", R + "test_cherry_picked_rejected_change_is_detected",
               R + "test_missing_uat_and_unknown_feature_are_blocked", H + "test_pending_uat_feature_in_release_is_blocked",
               H + "test_pending_feature_approved_in_manifest_is_blocked",
               H + "test_approved_but_unselected_feature_cannot_ride_along",
               H + "test_revocation_after_gate_blocks_pre_deploy_revalidation"]},
    {"id": "A3", "title": "No Test-only commit (temporary code, Test merge commits) reaches the release",
     "tests": [R + "test_scenario_a_contaminated_release_is_blocked",
               R + "test_test_only_commits_not_masked_by_another_contaminated_feature",
               R + "test_direct_commit_on_release_branch_is_unattributed"]},
    {"id": "A4", "title": "An accidental Test-to-feature merge is detected and blocked by CI even without hooks; "
                          "safe recovery restores a releasable state",
     "tests": [R + "test_scenario_a_detection_of_test_merge", R + "test_scenario_a_detection_by_message_without_test_ref",
               R + "test_branch_policy_blocks_test_into_feature", R + "test_scenario_d_hooks_removed_ci_still_blocks",
               R + "test_scenario_c_revert_cleanup_is_still_blocked_then_recovered"]},
    {"id": "A5", "title": "Teams keep working in shared Test: branches that never merged Test are not flagged; "
                          "a fresh clone gives the same verdict",
     "tests": [H + "test_shared_test_does_not_disrupt_features_that_never_merged_it",
               R + "test_scenario_b_fresh_clone_without_local_metadata"]},
    {"id": "A6", "title": "Developer records reach the release owner; missing, incomplete, orphaned, rewritten "
                          "or contaminated records are reported and block selection",
     "tests": [H + "test_two_repo_reconciliation_reports_missing_and_incomplete_records",
               H + "test_two_repo_reconciliation_detects_contaminated_and_rewritten_approvals",
               H + "test_complete_records_are_ready", H + "test_branch_cut_from_a_recorded_branch_is_not_a_missing_record",
               R + "test_traceability_complete_and_incomplete"]},
    {"id": "A7", "title": "Interrupted and repeated runs are safe: identical verdicts, no half-written reports, "
                          "audit failures and incomplete clones fail closed",
     "tests": [H + "test_repeated_runs_give_identical_verdicts_and_a_valid_audit_chain",
               H + "test_interrupted_audit_write_blocks_the_next_mandatory_run",
               H + "test_interrupted_report_write_never_leaves_a_half_written_report",
               R + "test_audit_failure_fails_closed", R + "test_audit_report_and_tamper_detection",
               R + "test_shallow_clone_is_rejected", R + "test_missing_integration_ref_fails_closed"]},
    {"id": "A8", "title": "UAT approvals cannot be forged, back-dated, rewritten or self-granted; the release is "
                          "bound to the exact registry revision it was approved against",
     "tests": [H + "test_new_decision_needs_allow_listed_authorised_active_approver",
               H + "test_missing_or_corrupt_allow_list_fails_closed", H + "test_release_blocks_on_unauthorised_approver",
               H + "test_back_dated_decision_is_rejected_per_feature", H + "test_registry_pin_required_matched_and_skippable",
               U + "test_append_only_history_enforced", U + "test_submitter_cannot_self_approve",
               R + "test_segregation_of_duties", R + "test_git_wrapper_refuses_destructive_commands"]},
    {"id": "A9", "title": "Repository configuration is consistent (CODEOWNERS paths exist, documented hook path is real, "
                          "shipped data passes strict production options)",
     "tests": [H + "test_every_codeowners_path_exists", H + "test_docs_point_to_the_real_hooks_directory",
               H + "test_hooks_are_executable", H + "test_shipped_sample_data_passes_strict_production_options",
               C + "test_shipped_sample_manifest_uses_the_client_process"]},
    {"id": "A10", "title": "Client process enforced: RS[0-9]* Stage releases carry selected features (PENDING allowed, "
                           "FAILED or unrecorded blocked); RP[0-9]* Production releases carry only commits that passed "
                           "UAT on Stage; disallowed branch flows, wrong targets and spoofed creators are blocked",
     "tests": [C + "test_stage_release_deploys_selected_pending_features_for_uat",
               C + "test_stage_release_cannot_contain_a_failed_feature_or_one_without_record",
               C + "test_production_release_from_uat_on_stage_is_approved",
               C + "test_production_requires_the_approved_commit_to_have_been_on_stage",
               C + "test_production_assembled_from_the_stage_release_branch_is_blocked",
               C + "test_release_creator_identity_and_target_are_enforced",
               C + "test_manifest_naming_follows_rs_rp_branches", C + "test_stage_merged_into_feature_is_detected",
               C + "test_released_features_are_reported_released_not_untested",
               C + "test_manifest_version_is_judged_not_the_newest_pending_one"],
     "prefix_tests": [C + "test_branch_policy_of_the_client_process"]},
    {"id": "A11", "title": "Bypasses found in the review stay closed (squash of test with default message, "
                           "evil merge, code under release-data/, test merge then test reset, cherry-pick) "
                           "without false positives for squash-merges into test",
     "tests": [C + "test_attack_a_squash_of_test_with_default_message_is_blocked",
               C + "test_attack_b_evil_assembly_merge_is_blocked_by_default",
               C + "test_attack_c_code_hidden_under_release_data_is_blocked",
               C + "test_attack_d_test_merge_then_test_reset_is_blocked_by_message",
               C + "test_attack_d_custom_message_is_caught_while_test_history_is_kept",
               C + "test_cherry_picked_test_only_commit_is_still_detected",
               C + "test_squash_merge_into_test_does_not_falsely_block_a_correct_release"]},
    {"id": "A12", "title": "Hook reliability (developer safety): missing, disabled, wrongly installed, broken-symlink, "
                           "non-executable, modified, corrupted and outdated hooks are detected; a self-test proves "
                           "installed hooks block; every hook run writes an audit record; no workflow depends on hooks",
     "tests": [K + "test_correct_installation_is_healthy", K + "test_missing_installation_is_detected",
               K + "test_hooks_path_to_missing_directory_is_detected", K + "test_hooks_path_to_another_directory_is_detected",
               K + "test_broken_symlink_hooks_directory_is_detected", K + "test_broken_symlink_hook_is_detected",
               K + "test_renamed_hook_is_reported_disabled", K + "test_non_executable_hook_is_detected",
               K + "test_locally_modified_hook_fails_the_checksum", K + "test_outdated_hook_version_is_detected",
               K + "test_stale_copied_hooks_are_detected", K + "test_lock_matches_the_repository_hooks",
               K + "test_stale_lock_is_detected", K + "test_self_test_proves_installed_hooks_block",
               K + "test_self_test_uses_the_python_detector_when_available",
               K + "test_self_test_catches_a_hook_that_no_longer_blocks", K + "test_self_test_catches_a_non_executable_hook",
               K + "test_every_hook_execution_writes_an_audit_record",
               K + "test_hook_still_works_when_the_audit_log_cannot_be_written",
               K + "test_health_check_writes_its_own_audit_record", K + "test_no_workflow_depends_on_hooks",
               K + "test_git_wrapper_allows_only_reading_config"],
     "prefix_tests": [K + "test_disabled_hooks_path_is_detected", K + "test_corrupted_hook_is_detected"]},
    {"id": "A13", "title": "Central governance layer works with no hooks installed: the manifest tracks release id, "
                           "approved and rejected features and approval metadata (checked against the registry); the "
                           "registry tracks feature, version, status, approver, date and evidence; the engine verifies "
                           "every released feature exists, passed UAT, rejected features are excluded and no "
                           "unidentified change is included",
     "tests": [G + "test_manifest_tracks_release_id_features_and_approval_metadata",
               G + "test_release_without_release_id_or_feature_lists_is_rejected",
               G + "test_registry_rejects_an_unknown_status_and_a_passed_decision_without_evidence",
               G + "test_hotfix_and_bugfix_branches_are_valid_feature_branches",
               G + "test_matching_approval_metadata_is_accepted",
               G + "test_same_instant_in_another_timezone_is_the_same_approval",
               G + "test_missing_approval_metadata_warns_and_is_required_by_the_gate",
               G + "test_newer_revocation_makes_recorded_approval_metadata_stale",
               G + "test_every_released_feature_exists", G + "test_every_feature_passed_uat",
               G + "test_rejected_features_are_excluded", G + "test_no_unidentified_change_is_included",
               G + "test_central_layer_runs_end_to_end_with_hooks_disabled"],
     "prefix_tests": [G + "test_malformed_approval_metadata_is_rejected_by_the_schema",
                      G + "test_registry_entry_requires_each_tracked_field",
                      G + "test_approval_metadata_that_differs_from_the_registry_blocks"]},
    {"id": "A14", "title": "Reverse merge governance: each test -> feature merge is recorded (when, who, branch, "
                           "commit); CI detects it with no hooks on a fresh clone; a release with an incomplete "
                           "cleanup (not started, reverted, files deleted) is blocked; a cleanup conflict is blocked, "
                           "audited and points to the documented recovery, which then succeeds",
     "tests": [V + "test_scenario1_reverse_merge_incident_records_when_who_branch_commit",
               V + "test_scenario1_detection_writes_a_reverse_merge_audit_event",
               V + "test_scenario1_hook_detection_is_labelled_with_its_source",
               V + "test_scenario2_hook_missing_ci_still_detects",
               V + "test_scenario3_cleanup_not_started_blocks_the_release",
               V + "test_scenario3_revert_is_not_a_completed_cleanup",
               V + "test_scenario3_deleting_the_files_by_hand_is_not_a_cleanup",
               V + "test_scenario3_completed_cleanup_rebuild_and_re_uat_is_approved",
               V + "test_scenario4_cleanup_conflict_is_recognised",
               V + "test_scenario4_cleanup_conflict_blocks_release_audits_and_points_to_recovery",
               V + "test_scenario4_recovery_after_a_cleanup_conflict_is_approved",
               V + "test_every_recovery_reference_exists_in_the_runbook"]},
    {"id": "A15", "title": "Release integrity: Release = Approved - Rejected - Foreign test artifacts, proven per "
                           "commit in a certificate; the certificate is re-checked independently from git, and a "
                           "tampered, forged, incomplete or stale certificate is rejected",
     "tests": [I + "test_correct_release_satisfies_the_equation_with_a_complete_certificate",
               I + "test_independent_recheck_accepts_the_correct_release",
               I + "test_contaminated_release_certificate_names_every_foreign_commit",
               I + "test_independent_recheck_rejects_the_contaminated_release",
               I + "test_direct_commit_on_the_release_branch_is_unattributed",
               I + "test_governance_commit_is_certified_as_governance",
               I + "test_editing_the_certificate_without_its_digest_is_detected",
               I + "test_forged_contaminated_certificate_still_fails_from_git",
               I + "test_forged_governance_claim_for_code_fails",
               I + "test_hiding_a_commit_from_the_certificate_is_detected",
               I + "test_release_branch_moved_after_certification_is_stale",
               I + "test_release_manager_rechecks_the_gate_report_from_the_command_line"],
     "prefix_tests": [I + "test_missing_or_unsupported_certificate_fails_closed"]},
    {"id": "A16", "title": "Traceability: every production commit traces to release, feature, PR, UAT approval and an "
                           "authorised approver (before and after deployment); a commit or link that cannot be traced "
                           "blocks; reports are generated as JSON, Markdown and CSV and are safe to open",
     "tests": [T + "test_every_production_commit_traces_to_release_feature_pr_uat_and_approver",
               T + "test_after_deployment_the_production_merge_on_main_is_traced",
               T + "test_governance_commit_is_traced_to_the_release",
               T + "test_direct_commit_without_feature_is_untraceable",
               T + "test_contaminated_release_lists_every_foreign_commit_as_untraceable",
               T + "test_unauthorised_approver_breaks_the_chain",
               T + "test_manifest_approval_that_names_another_uat_entry_breaks_the_chain",
               T + "test_missing_pr_breaks_the_chain",
               T + "test_reports_are_written_as_json_markdown_and_csv",
               T + "test_reports_neutralise_formula_and_table_injection_in_commit_subjects",
               T + "test_release_manager_traces_a_single_production_commit",
               "test_release_validator.py::test_traceability_complete_and_incomplete"]},
    {"id": "A17", "title": "Multi-repository support: developer clones A and B, the release manager clone and a fresh "
                           "clone reach the same verdict; local-only branches, governance data and audit events are "
                           "ignored, refused or reported; stale, pruned, unfetched and shallow clones are detected",
     "tests": [MC + n for n in (
         "test_every_clone_reaches_the_same_verdict", "test_unpushed_stage_deployment_is_not_uat_evidence",
         "test_fresh_clone_is_consistent_and_matches_the_server", "test_clone_that_missed_a_push_is_stale_until_it_fetches",
         "test_local_branches_with_governed_names_are_reported_not_used", "test_unpushed_governance_data_is_local_only",
         "test_shallow_clone_and_missing_origin_are_reported",
         "test_unreachable_server_fails_closed_and_offline_is_only_a_warning",
         "test_local_manual_audit_event_is_refused_or_marked_as_draft",
         "test_manual_event_that_exists_only_locally_is_an_error", "test_ci_records_manual_events_normally",
         "test_governance_record_workflow_is_central_and_published")]},
    {"id": "A18", "title": "Failure modes: force push (feature, stage, lost commit), rebase (copies of other teams' "
                           "commits even after their branch was deleted, without flagging an owner's own rebase), "
                           "and missing manifest or registry all fail closed",
     "tests": [FM + n for n in (
         "test_owner_rebasing_their_own_feature_is_not_blocked",
         "test_rebased_feature_without_new_uat_is_not_the_approved_version",
         "test_force_pushed_feature_keeps_the_approved_commit_releasable",
         "test_force_pushed_stage_removes_uat_evidence_and_blocks",
         "test_approved_commit_lost_to_a_force_push_fails_closed")],
     "prefix_tests": [FM + "test_rebase_that_copies_another_teams_commits_is_blocked",
                      FM + "test_missing_governance_data_fails_closed_at_the_cli"]},
    {"id": "A19", "title": "Security: the tools judge the real history despite replace refs, grafts and redirecting "
                           "environment; tampering, an unexpected origin and borrowed objects are reported without "
                           "leaking credentials; the git wrapper refuses every writing command; no unsafe command "
                           "(reset --hard, clean -f, force push, reset to ORIG_HEAD, checkout --, branch -D) is recommended",
     "tests": [SH + n for n in (
         "test_redirecting_environment_variables_are_ignored",
         "test_clone_check_reports_an_unexpected_origin_without_leaking_credentials",
         "test_clone_check_warns_about_borrowed_objects", "test_no_unsafe_command_is_recommended",
         "test_every_force_push_advice_uses_a_lease")],
     "prefix_tests": [SH + "test_history_override_does_not_change_the_verdict",
                      SH + "test_git_wrapper_refuses_every_writing_command",
                      SH + "test_clone_check_reports_history_override"]},
    {"id": "G1", "title": "KNOWN GAP: Test content imported with an edited squash message, or by a custom-message "
                          "merge followed by a reset of test, is not detected",
     "known_gap": [C + "test_attack_a_squash_of_test_with_edited_message_is_blocked",
                   C + "test_attack_d_test_merge_custom_message_then_reset_is_blocked"]},
    {"id": "M1", "title": "Server-side enforcement on the real GitHub Enterprise instance: required checks, rulesets, "
                          "CODEOWNERS review and the production environment block a UI merge and a deployment",
     "manual": "Run on a sandbox GHES repository; record PR links and screenshots (docs/governance-enhancements.md §8)."},
    {"id": "M2", "title": "Support owner, operational effort, setup and rollback accepted by the delivery and client leads",
     "manual": "Sign-off in the review (docs/governance-enhancements.md §9-§10)."},
]


def _git(*args: str) -> str:
    proc = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False)
    return proc.stdout.strip()


def run(out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    junit = out / "junit.xml"
    started = dt.datetime.now(dt.timezone.utc)
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={junit}",
                           str(ROOT / "tests")], cwd=ROOT, capture_output=True, text=True)
    outcomes: dict[str, str] = {}
    if junit.exists():
        for case in ET.parse(junit).getroot().iter("testcase"):
            name = case.get("classname", "").split(".")[-1] + ".py::" + case.get("name", "")
            status = "passed"
            skipped = case.find("skipped")
            if case.find("failure") is not None or case.find("error") is not None:
                status = "failed"           # includes XPASS(strict): a known gap that started passing
            elif skipped is not None:
                status = "xfail" if skipped.get("type") == "pytest.xfail" else "skipped"
            outcomes[name] = status

    results, all_ok = [], True
    for c in CRITERIA:
        if "manual" in c:
            results.append({**c, "result": "MANUAL"})
            continue
        if "known_gap" in c:
            # Expected-to-fail attacks. OPEN while they still succeed; a strict XPASS fails the suite instead.
            per_test = {t: outcomes.get(t, "not-run") for t in c["known_gap"]}
            results.append({**c, "result": "OPEN" if all(v == "xfail" for v in per_test.values()) else "CHECK",
                            "per_test": per_test})
            continue
        per_test = {t: outcomes.get(t, "not-run") for t in c["tests"]}
        for prefix in c.get("prefix_tests", []):        # parametrised tests: every case must pass
            cases = {k: v for k, v in outcomes.items() if k.startswith(prefix + "[")}
            per_test.update(cases or {prefix: "not-run"})
        ok = all(v == "passed" for v in per_test.values())
        all_ok &= ok
        results.append({**c, "result": "PASS" if ok else "FAIL", "per_test": per_test})

    meta = {
        "generated_at": started.isoformat().replace("+00:00", "Z"),
        "commit": _git("rev-parse", "HEAD") or "unknown",
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD") or "unknown",
        "working_tree_clean": _git("status", "--porcelain") == "",
        "python": platform.python_version(), "platform": platform.platform(),
        "tests_total": len(outcomes), "tests_passed": sum(v == "passed" for v in outcomes.values()),
        "tests_xfail": sum(v == "xfail" for v in outcomes.values()),
        "pytest_exit_code": proc.returncode,
    }
    (out / "acceptance-results.json").write_text(json.dumps({"meta": meta, "criteria": results}, indent=2) + "\n")

    lines = ["# Acceptance results (recorded, not predicted)", "",
             f"- Generated: {meta['generated_at']}",
             f"- Commit: `{meta['commit']}` on `{meta['branch']}`"
             + ("" if meta["working_tree_clean"] else " (**uncommitted changes present**)"),
             f"- Environment: Python {meta['python']}, {meta['platform']}",
             f"- Test suite: {meta['tests_passed']}/{meta['tests_total']} passed, {meta['tests_xfail']} known gap(s) "
             f"recorded as expected failures (pytest exit {meta['pytest_exit_code']})",
             "", "| ID | Criterion | Result | Evidence (tests) |", "|---|---|---|---|"]
    for r in results:
        if r["result"] == "MANUAL":
            lines.append(f"| {r['id']} | {r['title']} | MANUAL | {r['manual']} |")
        elif "known_gap" in r:
            evidence = "<br>".join(f"{'⚠️' if v == 'xfail' else '❓'} `{t.split('::')[1]}` ({v})"
                                   for t, v in r["per_test"].items())
            lines.append(f"| {r['id']} | {r['title']} | **{r['result']}** | {evidence} |")
        else:
            evidence = "<br>".join(f"{'✅' if v == 'passed' else '❌'} `{t.split('::')[1]}`" for t, v in r["per_test"].items())
            lines.append(f"| {r['id']} | {r['title']} | **{r['result']}** | {evidence} |")
    lines += ["", "Automated criteria run real git repositories through the same scripts CI runs. "
              "MANUAL criteria require evidence from the GitHub Enterprise sandbox and sign-off in the review. "
              "OPEN rows are known gaps: the attack still succeeds today (recorded as an expected failure); "
              "see docs/governance-enhancements.md for the mitigation and the proposed content-level check."]
    (out / "acceptance-results.md").write_text("\n".join(lines) + "\n")

    for r in results:
        print(f"{r['id']:3} {r['result']:6} {r['title']}")
    print(f"\nEvidence written to {out}/acceptance-results.md")
    return 0 if all_ok and proc.returncode == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=Path("acceptance-evidence"))
    return run(parser.parse_args().out)


if __name__ == "__main__":
    sys.exit(main())

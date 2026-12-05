"""Thirty distinct named contracts per package, in addition to the independently scored numerical corpus."""
from contextlib import ExitStack
from functools import wraps
import inspect
import json
from pathlib import Path
import reprlib
import sys
import time
import unittest
from unittest.mock import patch

# Each row represents one level. These are package-authored assertions selected for breadth.
CASES = {
"atlas": [
"ratio_variants income_and_cash interest_and_ratios retrieval_and_provenance health_and_example routes source_checks discovery_matches_registry missing_data_and_protocol named_amounts_and_education_scope",
"threshold_and_invalid_units statements_budget_and_scenarios report_and_discrepancy csv_units_and_permissions workbook_reads_literal_values pdf_page_provenance dated_comparison mode_and_model_failures retry_counts_and_stream cli_mock_and_interactive",
"cancellation_and_timeout output_overrun_and_private_context zero_budget_and_retry_exhaustion duplicate_fields authority_never_from_wire isolation_approval_limits_and_template concurrent_quota_and_sensitive_fields full_plan_preflight model_faults_and_tool_calls dangling_evidence_rejected"],
"athena":[
"exact_stats complex_roots constants chemistry trace practice_keys catalog image source_specific models",
"first_principles integral_domains conversion_and_assumptions every_formula no_balance ambiguous_options extra_visuals office_and_csv pdf_locator planner_bounds",
"real_domain ellipse_derivation matrix_polynomial expressions_blocked grading_domains_work_units adaptive_and_rubric index_refresh_and_grants worker_deadline scoped_personalization delegation_and_integrity"],
"chronos":[
"modes scoped_read_modes_and_stream case_outputs_registered native_record_shape cli_entrypoints conditional_schedule calendar_scope_and_free_intervals persistent_reminder_and_receipt memory_and_calendar_scope changes_reports_and_telemetry",
"edges cpm_and_resource_serialization priority_budget_and_windows templates_and_recursion study_risks_recurrence_and_reminder_controls trusted_action_binding timezone_dst invalid_cycle_explained_and_calendar_adapter edit_preserves_delivery_cursor_pause_and_snooze briefings_use_finished_work_in_the_selected_period",
"known_random_dags_and_independent_capacity_oracle crash_restore_and_transaction_rollback unknown_external_and_restart atomic_claim_and_duplicate_create verified_only_and_failure_barrier global_resource_budget bookings_cut_capacity_windows_and_can_consume_all_time only_one_dispatch_grant_and_legacy_effects_require_reconciliation hard_exit_and_reopen artifact_verification"],
"forge":[
"semantic_route manifest_and_cli native_python_fixture strict_json invalid_request_is_structured streaming git_local_loose_objects workspace_constraints atlas_reference titan_reference",
"model_generates_targeted_general_feature incremental_index_updates syntax_and_blanks_cannot_be_applied standalone_payload_and_usage workspace_secrets reject_untrusted_authority network_and_budgets model_cannot_invoke_tool atlas_gateway_fixture docker_requires_pinned_image",
"approval_and_rollback_conflict failed_publication_recovers unknown_repo_code_is_not_executed memory_scope_versions_and_staleness late_unauthorized_step_preflight reviewed_isolated_adapter large_duplicates_stream_within_budget hardlink timeout_and_cancellation acceptance_suite"],
"muse":[
"public_commands pure_tools_through_agent layouts_are_domain_specific color_boundaries_and_scales manifest_and_schemas passive_asset_containers actual_hub_parser peer_gateway reference_cli_and_approved_package local_compatible_transport",
"12_acceptance_fixtures both_tool_lists_and_host_permission asset_register_duplicate_metadata_and_optimizer artifact_dedup_and_preservation quantity_budget_and_missing_measurements normals_scale_and_geometry_types invalid_scene_timeline_and_hub cli_export_requires_host_grant_and_creates_html seven_peer_envelopes_and_validation json_cannot_grant_exports",
"image_provider_and_vision_privacy nested_transform_equivalent_to_world_transform csp_trust_boundary_and_static_export scoped_memory_and_design_rollback model_failure_preserves_deterministic_result rate_limit_token_accounting_and_mock_stream model_timeout_and_cancel untrusted_text_stays_data unauthorized_refs_and_document resource_and_path_limits"],
"nexus":[
"expected_value regret cost_benefit reversibility sound_argument_is_not_flagged hidden_assumptions_in_text quick_mode_is_concise_and_uses_no_model conditions register_priorities_and_expected_loss pareto",
"decision_tree consistent_and_inconsistent feasible_eliminated_unknown_and_units scenario_probabilities_validated specific_weaknesses unknown_component_and_dependency_cycle premortem_from_gaps invalid_probability_and_partial_inputs exact_scores_and_hard_constraint_override classification_fragility_and_downgrade",
"weight_breakpoints_are_exact tornado_and_corners conflicting_specialists no_majority_vote disagreements_and_evidence_comparison agreement_is_not_verification contradicted_proposal allocation_exact cpm_and_capacity_bound internal_inconsistency_and_overclaiming"],
"oracle":[
"text_formats_locations html_dates_navigation_and_identity docx_binary_worker xlsx_literal_and_cached_values provider_normalization current_release_dates type_and_framing filters_and_index_update manifest_and_strict_json wire_invalid_status",
"academic_comparison citation_candidates document_only_graph_and_conflict tool_budget outage_uses_local entity_comparison_preserves_missing_cells compound_claims_and_dated_conditions lookup_wiki_and_webpage_workflow pdf_unreadable_page_keeps_other_evidence permission_boundary",
"all_reference_labels_and_relationships correlated_observations_require_documented_origins deadline_preserves_verified_source cancel_resume_and_revocation memory_scope_versioning_and_retention semantic_id_selection_with_explicit_excerpt_grants instruction_in_document_and_secret_line model_cannot_request_tools model_calls_respect_zero_budget no_external_calls_for_blocked_secret_query"],
"quantum":[
"descriptives_match_independent_calculation mode_handling correlation missing_patterns csv_types_and_provenance numeric_with_stray_text_is_recorded group_comparison_and_trend planted_problems summary_answers_the_question missing_target_asks",
"schema_validation leakage_detection wilson_published_value classification_metrics_hand_computed regression_metrics simple_regression_matches_linregress pipeline_logs_and_replays model_outage_keeps_deterministic_results regression_and_time_split search_bounded",
"welch_matches_manual_formula multiple_comparison_corrections_hand_computed group_split_keeps_groups_apart confound_detected bootstrap_reproducible_and_covers_mean reservoir_sampling_is_uniform_and_seeded leakage_gate_excludes_feature ram_limit_kills_child time_limit_kills_child identical_seeded_runs_reproduce"],
"sentinel":[
"supported_manifest_types integrity_baselines reject_duplicate_json_keys provider_configuration_boundaries discovery_diagnostics_mock_and_missing_scope modes_and_policy_probe outside_workspace_rejected verification_failing_exit report_exports_preserve_existing_file filename_trace_without_exported_private_directory",
"dependency_boundaries_and_conditional_versions static_rules_and_positive_controls compare_policy_revisions event_raw_content_never_appears verification_requires_positive_and_negative_controls malformed_xml_and_binary_are_inert bound_policy_actions resource_caps_and_deadline desktop_gate_requires_native_confirmation remote_device_states_fail_closed",
"labeled_evaluation scoped_memory_correction_revocation_deletion_and_retention forged_scope_model_and_tool_grants unrecognized_instructions_cannot_invoke_tools untrusted_provider_data_is_projected canary_all_output_channels cache_rechecks_changed_files_and_authority provider_cancel_timeout_and_retry malformed_file_preserves_prior_findings untrusted_model_tool_call_dropped"],
"titan":[
"margins_and_break_even core_metrics natural_language_metrics definition_uses_curated_reference scenarios rice_ice segments_icp_and_hypotheses growth_cagr_share_scenarios risk_register idea_without_customer_needs_clarification",
"bottom_up_and_missing_citation top_down_with_claim_mismatch cost_value_discount_freemium funnel_sample_size_channels tiers_sensitivity_and_wtp competitor_prices_staleness_and_currency scenario_comparison approved_memory regulated_and_crowded phases_timing_and_gates",
"invented_market_figures_removed evidenced_brief_completes_without_overclaiming contradictory_evidence conflicting_and_stale_evidence guarantees_deception_and_contradictions_removed decision_matrix_sensitivity_and_opportunity_cost research_unavailable_is_disclosed user_supplied_numbers_must_match_inputs missing_and_bogus_sources attractive_idea_with_weak_demand"],
}


def flatten(suite):
    for case in suite:
        if isinstance(case,unittest.TestSuite):
            yield from flatten(case)
        else:
            yield case


def run(agent, output):
    root=Path.cwd()
    sys.path.insert(0,str(root))
    suite=unittest.defaultTestLoader.discover("tests",top_level_dir="." if (root/"tests/__init__.py").exists() else None)
    inventory={case._testMethodName:case for case in flatten(suite)}
    rows=[]
    samples=[]
    def traced(name, original):
        @wraps(original)
        def wrapped(test,*args,**kwargs):
            if len(samples)<12:
                samples.append({"assertion":name,"operands":[reprlib.repr(arg)[:220] for arg in args[:2]]})
            return original(test,*args,**kwargs)
        return wrapped
    with ExitStack() as stack:
        for method in ("assertEqual","assertAlmostEqual","assertTrue","assertFalse","assertIn","assertNotIn","assertIsNone",
                       "assertGreater","assertGreaterEqual","assertLess","assertRaises","assertRaisesRegex","assertIsNotNone"):
            stack.enter_context(patch.object(unittest.TestCase,method,traced(method,getattr(unittest.TestCase,method))))
        for level, group in zip(("basic","intermediate","advanced"),CASES[agent]):
            for name in group.lower().split():
                test=inventory["test_"+name]
                func=getattr(type(test),test._testMethodName)
                source=inspect.getsource(func)
                module=Path(inspect.getsourcefile(func)).relative_to(root).as_posix()
                statements=[line.strip()[:275] for line in source.splitlines() if "self.assert" in line]
                samples.clear()
                start=time.perf_counter()
                result=unittest.TestResult()
                unittest.TestSuite([test]).run(result)
                elapsed=(time.perf_counter()-start)*1000
                errors=result.errors+result.failures
                reason=[failure.splitlines()[-1][:300] for _,failure in errors]+[r for _,r in result.skipped]
                rows.append({"id":agent+"."+test.id(),"difficulty":level,"input":source,"source":module,
                             "expected":statements or ["Pass the assertions in the referenced fixture and its helpers."],
                             "actual":{"captured_assertions":samples.copy(),"errors":len(errors),"skips":len(result.skipped)},
                             "status":"fail" if errors else "skipped" if result.skipped else "pass",
                             "ms":elapsed,"failure":" | ".join(reason)[:500]})
                output.write_text(json.dumps(rows,indent=2),encoding="utf8")


if __name__=="__main__":
    run(sys.argv[1],Path(sys.argv[2]))

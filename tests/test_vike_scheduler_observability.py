from pathlib import Path
import unittest

from scripts.vike_cycle_status import classify_cycle_status


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "vike-bounded-market-cycle.yml"
KEEPALIVE_WORKFLOW = ROOT / ".github" / "workflows" / "render-free-keepalive.yml"


class TestVikeCycleStatus(unittest.TestCase):
    def test_only_completed_is_success(self):
        self.assertEqual(classify_cycle_status("COMPLETED"), "success")

    def test_retryable_requests_later_resume(self):
        self.assertEqual(classify_cycle_status("RETRYABLE"), "resume")

    def test_active_states_remain_pending(self):
        for status in ("QUEUED", "RUNNING"):
            with self.subTest(status=status):
                self.assertEqual(classify_cycle_status(status), "pending")

    def test_failure_states_are_not_success(self):
        for status in ("FAILED", "CANCELLED", "ERROR", "REJECTED"):
            with self.subTest(status=status):
                self.assertEqual(classify_cycle_status(status), "failure")

    def test_unknown_and_case_normalization(self):
        self.assertEqual(classify_cycle_status("  running "), "pending")
        self.assertEqual(classify_cycle_status("future-state"), "unknown")


class TestVikeSchedulerWorkflowContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = WORKFLOW.read_text(encoding="utf-8")

    def test_schedule_and_manual_dispatch_are_both_available(self):
        self.assertIn("schedule:", self.workflow)
        self.assertIn('cron: "9,24,39,54 * * * *"', self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)

    def test_runs_are_not_cancelled_by_overlapping_schedule(self):
        self.assertIn("group: vike-bounded-market-data-cycle", self.workflow)
        self.assertIn("cancel-in-progress: false", self.workflow)

    def test_each_invocation_has_a_distinct_request_key(self):
        self.assertIn(
            'X-Vike-Request-Key: ${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}',
            self.workflow,
        )

    def test_resume_path_uses_the_cycle_id_returned_by_the_start_endpoint(self):
        self.assertIn(
            "cycle_id=\"$(jq -er '.cycle_id' artifacts/vike-cycle-start.json)\"",
            self.workflow,
        )
        self.assertIn("/api/vike/research/cycle/${cycle_id}", self.workflow)
        self.assertIn("subsequent scheduled invocations", self.workflow)
        self.assertEqual(self.workflow.count("--request POST"), 1)

    def test_non_terminal_cycle_cannot_be_reported_as_success(self):
        self.assertIn("python scripts/vike_cycle_status.py", self.workflow)
        self.assertIn("exit 1", self.workflow)
        self.assertIn("terminal_status", self.workflow)

    def test_run_provenance_and_final_status_are_recorded(self):
        self.assertIn("GITHUB_EVENT_NAME", self.workflow)
        self.assertIn("GITHUB_RUN_ID", self.workflow)
        self.assertIn("GITHUB_RUN_ATTEMPT", self.workflow)
        self.assertIn("GITHUB_STEP_SUMMARY", self.workflow)
        self.assertIn("vike-cycle-metadata.json", self.workflow)

    def test_summary_uses_printf_and_escapes_markdown_code_ticks(self):
        self.assertIn("printf '%s\\n' \"- Trigger source:", self.workflow)
        self.assertIn("printf '%s\\n' \"- Workflow run:", self.workflow)
        self.assertNotIn('echo "- Trigger source: `', self.workflow)
        self.assertNotIn('echo "- Workflow run: `', self.workflow)

    def test_summary_lines_use_printf_without_shell_backticks(self):
        self.assertIn("printf '%s\\n' \"- Trigger source: $GITHUB_EVENT_NAME\"", self.workflow)
        self.assertIn("printf '%s\\n' \"- Workflow run: $GITHUB_RUN_ID", self.workflow)
        self.assertNotIn("printf '%s\\n' \"- Trigger source: `", self.workflow)

    def test_status_history_uses_real_newlines_not_literal_backslash_n(self):
        self.assertIn("printf '%s attempt=%s status=%s\\n'", self.workflow)
        self.assertIn("printf '%s attempt=%s status=POLL_ERROR\\n'", self.workflow)
        self.assertNotIn("status=%s\\\\n'", self.workflow)
        self.assertNotIn("status=POLL_ERROR\\\\n'", self.workflow)
        self.assertIn("printf '\\n- Cycle ID:", self.workflow)
        self.assertNotIn("printf '\\\\n- Cycle ID:", self.workflow)

    def test_schedule_has_distinct_quarter_hour_offset(self):
        self.assertIn('cron: "9,24,39,54 * * * *"', self.workflow)

    def test_metadata_is_serialized_without_shell_heredoc_interpolation(self):
        self.assertIn("python - <<'PY'", self.workflow)
        self.assertIn('os.environ["GITHUB_WORKFLOW_REF"]', self.workflow)
        self.assertNotIn("cat > artifacts/vike-cycle-metadata.json <<EOF", self.workflow)

    def test_nonterminal_checkpoint_is_not_reported_as_cycle_failure(self):
        self.assertIn("Cycle remains **${terminal_status}** after the bounded monitor window", self.workflow)
        self.assertIn("Cycle status: **RETRYABLE**", self.workflow)
        self.assertIn("a later scheduled invocation will resume it", self.workflow)
        self.assertNotIn("Last observed status: **RETRYABLE**", self.workflow)

    def test_scheduler_success_is_distinct_from_research_acceptance(self):
        self.assertIn("does not mean research acceptance", self.workflow)


class TestRenderKeepaliveWorkflowContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = KEEPALIVE_WORKFLOW.read_text(encoding="utf-8")

    def test_schedule_and_manual_dispatch_are_available(self):
        self.assertIn("schedule:", self.workflow)
        self.assertIn('cron: "5,15,25,35,45,55 * * * *"', self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)

    def test_liveness_and_readiness_are_checked_with_get_only_requests(self):
        self.assertIn("probe health /api/health", self.workflow)
        self.assertIn("probe ready /api/ready", self.workflow)
        self.assertIn("curl --fail-with-body", self.workflow)
        self.assertNotIn("--request POST", self.workflow)

    def test_health_must_remain_paper_only_and_database_ready(self):
        self.assertIn(".mode == ", self.workflow)
        self.assertIn(".database == ", self.workflow)

    def test_retries_are_bounded_and_responses_are_preserved(self):
        self.assertIn("--retry 3 --retry-all-errors", self.workflow)
        self.assertIn("timeout-minutes: 6", self.workflow)
        self.assertIn("actions/upload-artifact@v4", self.workflow)



if __name__ == "__main__":
    unittest.main()
